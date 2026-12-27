"""官方已验签/长连接事件归一化；群消息只接受明确 @ 本 bot。"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from typing import Any

from coreman.core.chat import background_runs, busy_choice, quiet_notice, stream_stop, topics
from coreman.core.chat.card_replies import REPLY_BUTTON
from coreman.core.crypto import Cipher
from coreman.core.feishu_cards.reply_buttons import ReplyClick, parse_form, parse_reply
from coreman.core.logging import get_logger
from coreman.core.personal_credentials.policy import parse_card_task_id, sealed_aad
from coreman.core.platforms.feishu_content import link_markdown, mention_names, with_mentions
from coreman.core.systems_catalog.member_writes import parse_card_ref as parse_member_write
from coreman.core.wecom.cards import parse_task_id
from coreman.core.wecom.messages import (
    AudioPart,
    FilePart,
    ImagePart,
    InboundMessage,
    Part,
    Sender,
    TextPart,
)

log = get_logger(__name__)

_RESOURCE_ID = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
# 选择卡片的题目 key 与选项 id（choice_answer、opt_0 这类），都是我们自己生成的短标识。
_CHOICE_KEY = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
# 任务里「以你的身份操作飞书文档」授权卡：`feishu_access.CARD_PREFIX` + 授权记录的 uuid。
_WORK_FEISHU_CARD = re.compile(
    r"personal:work_feishu:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
# 任务群解散确认卡：`personal:dissolve:` + 确认记录的 uuid，见 core/work_tasks/group_manage。
_DISSOLVE_CARD = re.compile(
    r"personal:dissolve:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
# 富文本 md 里的 @：`<at user_id="ou_xxx"></at>`。
_MD_AT = re.compile(r"""<at\s+user_id=["']?([^"'\s>]+)["']?\s*>[^<]*</at>""")


class _Mentions:
    """当前消息里的 @：对本机器人的去掉，其他人换成名字；认不出名字的原样留着。"""

    def __init__(self, mentions: object, bot_open_id: str) -> None:
        self.own: set[str] = set()
        self.ids: dict[str, str] = {}
        names = mention_names(mentions)
        for item in mentions if isinstance(mentions, list) else []:
            if not isinstance(item, dict):
                continue
            key, open_id = item.get("key"), (item.get("id") or {}).get("open_id")
            if open_id and open_id == bot_open_id:
                self.own.update(v for v in (key, open_id) if isinstance(v, str) and v)
            elif isinstance(open_id, str) and key in names:
                self.ids[open_id] = names[key]
        self.names = {key: name for key, name in names.items() if key not in self.own}

    def text(self, value: str) -> str:
        for key in self.own:
            # @_user_1 不能吃掉 @_user_10 的前半截。
            value = re.sub(re.escape(key) + r"(?!\d)", "", value)
        return with_mentions(value, self.names)

    def at(self, node: dict[str, Any]) -> str:
        """富文本的 at 节点。"""
        user_id = str(node.get("user_id") or "")
        if user_id in self.own:
            return ""
        name = node.get("user_name") or self.names.get(user_id) or self.ids.get(user_id)
        return f"@{name}" if name else ""

    def markdown(self, value: str) -> str:
        def replace(match: re.Match[str]) -> str:
            user_id = match[1]
            if user_id in self.own:
                return ""
            name = self.names.get(user_id) or self.ids.get(user_id)
            return f"@{name}" if name else match[0]

        return _MD_AT.sub(replace, value)


_CARD_TEXT_TAGS = {"text", "a", "md", "markdown", "plain_text", "lark_md", "code_block"}
_CARD_TEXT_LIMIT = 16_000


def _card_text(card: dict[str, Any]) -> str:
    """Readable text of a card sent by another bot.

    Links keep their label only: alert cards put signed console URLs in `href`, and those must
    not reach the model.
    """
    out: list[str] = []
    title = card.get("title")
    if isinstance(title, str) and title.strip():
        out.append(" ".join(title.split()) + "\n")

    def walk(node: object) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            text = node.get("text")
            value = text if isinstance(text, str) else node.get("content")
            if node.get("tag") in _CARD_TEXT_TAGS and isinstance(value, str):
                out.append(value)
                return
            for key, item in node.items():
                if key != "href":
                    walk(item)

    walk(card.get("elements"))
    return "".join(out)[:_CARD_TEXT_LIMIT].strip()


def _reply_click(
    raw: dict[str, Any], click: ReplyClick, *, bot_id: uuid.UUID, context: dict[str, Any]
) -> InboundMessage | None:
    """回复按钮：当作点击人在卡片所在会话里发给机器人的下一句话，内容就是按钮上的字。

    会话类型先按群记：飞书回调不带会话类型，网关应答前再按真实私聊记录改判（见
    `gateway_feishu.reply_buttons.settle`）；提问人以外的人点击也在那里拒绝。群里视同 @ 了
    机器人，回答引用这张卡片。去重键按「卡片消息 + 按钮行」：同一行只算一次。
    """
    header = raw.get("header") or {}
    event = raw.get("event") or {}
    operator = event.get("operator") or {}
    ctx = event.get("context") or {}
    user_id = str(operator.get("user_id") or "")
    chat_id = str(ctx.get("open_chat_id") or "")
    message_id = str(ctx.get("open_message_id") or "")
    event_id = str(header.get("event_id") or "")
    if not user_id or not chat_id or not message_id or not event_id:
        return None
    union_id = operator.get("union_id")
    return InboundMessage(
        platform="feishu",
        bot_id=bot_id,
        kind="message",
        chat_type="group",
        chat_id=chat_id,
        sender=Sender(
            platform_user_id=user_id,
            open_id=operator.get("open_id"),
            union_id=union_id if isinstance(union_id, str) and union_id else None,
        ),
        message_id=f"action:{message_id}:{click.row}" if click.row else f"action:{event_id}",
        mentions_bot=True,
        parts=[TextPart(text=click.text)],
        reply_context={
            **context,
            "chat_id": chat_id,
            "chat_type": "group",
            "message_id": message_id,
            REPLY_BUTTON: {
                "message_id": message_id,
                "row": click.row,
                "buttons": list(click.buttons),
                "label": click.label or click.text,
                "requester": click.requester,
                **({"expires": click.expires} if click.expires is not None else {}),
            },
        },
        raw=raw,
    )


def _post_nodes(rows: object) -> list[dict[str, Any]]:
    """富文本各段落里的节点，按原顺序。"""
    return [
        node
        for row in (rows if isinstance(rows, list) else [])
        for node in (row if isinstance(row, list) else [])
        if isinstance(node, dict)
    ]


def _post_image(message_id: str, key: str) -> ImagePart:
    return ImagePart(ref={"message_id": message_id, "file_key": key, "type": "image"})


def _normalize_event(
    raw: dict[str, Any],
    *,
    bot_id: uuid.UUID,
    app_id: str,
    bot_open_id: str,
    gateway_instance: str,
    now: datetime,
    allow_bot: bool = False,
    observe: bool = False,
    cipher: Cipher | None = None,
) -> InboundMessage | None:
    header = raw.get("header") or {}
    if header.get("app_id") != app_id:
        return None
    event = raw.get("event") or {}
    event_type = header.get("event_type")
    context: dict[str, Any] = {"gateway_instance": gateway_instance, "received_at": now.isoformat()}
    if event_type in {
        "im.chat.member.bot.added_v1",
        "im.chat.access_event.bot_p2p_chat_entered_v1",
    }:
        chat_id = str(event.get("chat_id") or "")
        if not chat_id or not header.get("event_id"):
            return None
        if event.get("last_message_id"):
            # 私聊每打开一次都会推；带着最近一条可见消息的，说明早就聊过，不是第一次进来。
            return None
        operator = event.get("operator_id") or {}
        kind = "group" if event_type == "im.chat.member.bot.added_v1" else "single"
        return InboundMessage(
            platform="feishu",
            bot_id=bot_id,
            kind="enter_chat",
            chat_type=kind,
            chat_id=chat_id,
            sender=Sender(platform_user_id=str(operator.get("user_id") or "")),
            message_id="welcome:" + str(header["event_id"]),
            reply_context={**context, "chat_id": chat_id, "chat_type": kind},
            raw=raw,
        )
    if event_type == "card.action.trigger":
        operator = event.get("operator") or {}
        ctx = event.get("context") or {}
        action = event.get("action") or {}
        value = action.get("value") or {}
        if not isinstance(value, dict):
            return None
        click = parse_reply(value) or parse_form(value, action.get("form_value"))
        if click is not None:
            return _reply_click(raw, click, bot_id=bot_id, context=context)
        task_id = str(value.get("task_id") or "")
        request_id = parse_card_task_id(task_id)
        credential = request_id is not None
        if (
            not credential
            and not parse_task_id(task_id)
            and not re.fullmatch(r"personal:[1-9][0-9]{0,18}", task_id)
            and busy_choice.parse_card_task_id(task_id) is None
            and topics.parse_card_task_id(task_id) is None
            and stream_stop.parse_card_task_id(task_id) is None
            and quiet_notice.parse_card_task_id(task_id) is None
            and background_runs.parse_card_task_id(task_id) is None
            and parse_member_write(task_id) is None
            and not _WORK_FEISHU_CARD.fullmatch(task_id)
            and not _DISSOLVE_CARD.fullmatch(task_id)
        ) or not header.get("event_id"):
            return None
        user_id = str(operator.get("user_id") or "")
        chat_id = str(ctx.get("open_chat_id") or "")
        message_id = str(ctx.get("open_message_id") or "")
        if not user_id or not chat_id or not message_id:
            return None
        selected: dict[str, list[str]] = {}
        form = action.get("form_value") or {}
        if not isinstance(form, dict):
            return None
        for key, entry in form.items():
            if isinstance(entry, str):
                selected[str(key)] = [entry]
            elif isinstance(entry, list) and all(isinstance(v, str) for v in entry):
                selected[str(key)] = entry
        if not form:
            # 单选题的一排按钮：选项写在按钮自己的 value 里，折成与表单提交一样的形状，
            # 后面的选择流程不用区分是按钮还是下拉框。
            question, option = value.get("question"), value.get("option")
            if (
                isinstance(question, str)
                and isinstance(option, str)
                and _CHOICE_KEY.fullmatch(question)
                and _CHOICE_KEY.fullmatch(option)
            ):
                selected[question] = [option]
        card_action: dict[str, Any] = {
            "task_id": task_id,
            "card_type": "form",
            "level": str(value.get("level") or ""),
            "event_key": str(value.get("event_key") or ""),
            "selected": selected,
        }
        allowed = value.get("allowed")
        if isinstance(allowed, list) and allowed:
            # 发在群里的任务提问卡：能回答的人，见 core/work_tasks/cards。
            card_action["allowed"] = [str(item) for item in allowed][:10]
        if request_id is not None:
            # 个人凭证：表单值在落库之前加密封存，入站事件与任务载荷里只有密文。
            # 没有加密器就丢弃这次回调——宁可让用户重填，也不能落一份明文。
            if cipher is None:
                return None
            values = {key: entry[0] for key, entry in selected.items() if len(entry) == 1}
            card_action = {
                "task_id": task_id,
                "card_type": "credential",
                "sealed": cipher.encrypt(
                    json.dumps(values, ensure_ascii=False),
                    sealed_aad(request_id),
                ),
            }
            decision = value.get("decision")
            if decision in ("confirm", "decline"):
                # 浏览器取到的密钥的确认卡：没有表单，只把点的是哪个按钮带过去。
                card_action["decision"] = decision
        return InboundMessage(
            platform="feishu",
            bot_id=bot_id,
            kind="card_action",
            chat_type="group",
            chat_id=chat_id,
            sender=Sender(platform_user_id=user_id, open_id=operator.get("open_id")),
            message_id="action:" + str(header["event_id"]),
            card_action=card_action,
            reply_context={**context, "chat_id": chat_id, "message_id": message_id},
            raw=raw,
        )
    if event_type != "im.message.receive_v1":
        return None
    sender = event.get("sender") or {}
    sender_type = sender.get("sender_type")
    if sender_type != "user" and not (allow_bot and sender_type == "bot"):
        return None
    identity = sender.get("sender_id") or {}
    # user_id 是租户内稳定 ID；应用 open_id 不跨 bot 复用，缺权限时保持未知身份。
    user_id = str(identity.get("user_id") or "") if sender_type == "user" else ""
    message = event.get("message") or {}
    mid, chat_id = str(message.get("message_id") or ""), str(message.get("chat_id") or "")
    chat_type = {"p2p": "single", "group": "group"}.get(str(message.get("chat_type") or ""))
    if not mid or not chat_id or not chat_type:
        return None
    mentions = message.get("mentions") or []
    mentioned = bool(bot_open_id) and any(
        isinstance(m, dict) and (m.get("id") or {}).get("open_id") == bot_open_id for m in mentions
    )
    # 没 @ 的群消息只有开了群聊旁听的机器人才收：落库后只更新旁听状态，不建对话任务。
    if chat_type == "group" and not mentioned and not observe:
        return None
    kind = str(message.get("message_type") or "")
    try:
        content = json.loads(message.get("content") or "{}")
    except (ValueError, TypeError):
        content = None
    if not isinstance(content, dict):
        # 这几类要从事件内容里取文字或资源 key，内容坏了没法处理；其余类型（合并转发等）
        # 本来就由 worker 按消息 ID 重新读取，事件里的内容只是占位，不能因为它丢掉整条消息。
        if kind in _PARSED_KINDS:
            return None
        content = {}
    parts: list[Part] = []
    people = _Mentions(mentions, bot_open_id)
    if kind == "text":
        parts.append(TextPart(text=people.text(str(content.get("text") or "")).strip()))
    elif kind == "post":
        post = content
        if "content" not in post and "content_v2" not in post:
            post = next(
                (
                    v
                    for v in content.values()
                    if isinstance(v, dict) and ("content" in v or "content_v2" in v)
                ),
                {},
            )
        title = post.get("title")
        if title:
            parts.append(TextPart(text=str(title)))
        images: list[str] = []
        for segment in _post_nodes(post.get("content_v2", post.get("content"))):
            tag = segment.get("tag")
            if tag in {"text", "code_block"}:
                parts.append(TextPart(text=str(segment.get("text") or "")))
            elif tag == "md":
                parts.append(TextPart(text=people.markdown(str(segment.get("text") or ""))))
            elif tag == "a":
                parts.append(TextPart(text=link_markdown(segment)))
            elif tag == "at":
                if mention := people.at(segment):
                    parts.append(TextPart(text=mention))
            elif tag == "img" and segment.get("image_key"):
                images.append(segment["image_key"])
                parts.append(_post_image(mid, segment["image_key"]))
        if "content_v2" in post:
            # content_v2 的 md 把图片写成 `![](image_key)`，独立的 img 节点只在 content 里：
            # 文字用前者保留 Markdown，图片从后者补齐。
            for segment in _post_nodes(post.get("content")):
                key = segment.get("image_key")
                if segment.get("tag") == "img" and key and key not in images:
                    images.append(key)
                    parts.append(_post_image(mid, key))
        files = post.get("files")
        if isinstance(files, list):
            for entry in files[:100]:
                if not isinstance(entry, dict) or entry.get("is_folder") is not False:
                    continue
                file_key = entry.get("file_key")
                if not isinstance(file_key, str) or not _RESOURCE_ID.fullmatch(file_key):
                    continue
                filename = entry.get("file_name")
                parts.append(
                    FilePart(
                        ref={"message_id": mid, "file_key": file_key, "type": "file"},
                        filename=str(filename) if filename else None,
                    )
                )
    elif kind in {"image", "file", "media"}:
        # 视频（media）按文件收：资源接口同样用 type=file 下载。
        key = content.get("image_key" if kind == "image" else "file_key")
        if key:
            ref = {
                "message_id": mid,
                "file_key": str(key),
                "type": "image" if kind == "image" else "file",
            }
            parts.append(
                ImagePart(ref=ref)
                if kind == "image"
                else FilePart(ref=ref, filename=content.get("file_name"))
            )
    elif kind == "interactive" and sender_type == "bot":
        parts.append(TextPart(text=_card_text(content)))
    elif kind == "audio":
        key = content.get("file_key")
        # 飞书语音只有音频文件，没有转写：worker 下载后交给转写服务（见 core/chat/transcribe）。
        parts.append(
            AudioPart(ref={"message_id": mid, "file_key": str(key), "type": "file"} if key else {})
        )
    # 其余类型（合并转发、用户发的卡片、表情包、名片、位置、日程、任务、投票等，以及缺资源 key 的
    # 视频）：这里不解析，worker 用「获取指定消息的内容」接口把它渲染成文字交给模型（与引用同一套
    # 渲染）。
    self_render = not parts and kind not in _PARSED_KINDS - {"media"}
    return InboundMessage(
        platform="feishu",
        bot_id=bot_id,
        kind="message",
        chat_type=chat_type,
        chat_id=chat_id,
        sender=Sender(
            platform_user_id=user_id,
            open_id=identity.get("open_id"),
            union_id=identity.get("union_id"),
            sender_type=sender_type,
        ),
        message_id=mid,
        mentions_bot=mentioned,
        parts=parts,
        reply_context={
            **context,
            "chat_id": chat_id,
            "chat_type": chat_type,
            "message_id": mid,
            "parent_id": message.get("parent_id"),
            "root_id": message.get("root_id"),
            # 话题里的消息才有：会话按话题分开（core/chat/topics.py）。
            "thread_id": message.get("thread_id"),
            "create_time": message.get("create_time"),
            **({"self_render": mid} if self_render else {}),
            # 提问人从手机还是电脑发的（需要 im:user_agent:read；只留分类，不存原始 UA）。
            **({"client": client} if (client := client_kind(sender.get("user_agent"))) else {}),
        },
        raw=raw,
    )


# 网关自己从事件内容里解析的消息类型；其余类型交给 worker 按消息 ID 重读（self_render）。
_PARSED_KINDS = frozenset({"text", "post", "image", "file", "media", "audio"})

_MOBILE_UA = re.compile(r"Android|iPhone|iPad|iOS|HarmonyOS|OpenHarmony|Mobile", re.IGNORECASE)


def client_kind(user_agent: Any) -> str | None:
    """飞书事件里的 user_agent → mobile / desktop；没有（缺权限）返回 None。"""
    if not isinstance(user_agent, str) or not user_agent.strip():
        return None
    return "mobile" if _MOBILE_UA.search(user_agent) else "desktop"


def _log_dropped(raw: dict[str, Any], reason: str) -> None:
    """私聊消息被丢弃时留一行（只记类型，不记内容）：用户发了没反应时能查到是网关丢的。

    群里没 @ 的消息天天大量丢弃，属于正常，不记。
    """
    header = raw.get("header") if isinstance(raw, dict) else None
    event = raw.get("event") if isinstance(raw, dict) else None
    message = event.get("message") if isinstance(event, dict) else None
    if not isinstance(header, dict) or header.get("event_type") != "im.message.receive_v1":
        return
    if not isinstance(message, dict) or message.get("chat_type") != "p2p":
        return
    log.info(
        "feishu_inbound_dropped",
        reason=reason,
        message_type=str(message.get("message_type") or "")[:40],
        message_id=str(message.get("message_id") or "")[:80],
    )


def normalize_event(raw: dict[str, Any], **kwargs: Any) -> InboundMessage | None:
    """无效平台载荷不进入任务；这里只捕捉解析错误，不捕捉持久化错误。"""
    try:
        if len(json.dumps(raw, ensure_ascii=False).encode()) > 1024 * 1024:
            _log_dropped(raw, "too_large")
            return None
        message = _normalize_event(raw, **kwargs)
        if message is None:
            _log_dropped(raw, "ignored")
        if message is not None:
            # 回调 token 只属于传输认证，持久审计不保留可复用凭据。
            safe_header = {k: v for k, v in (raw.get("header") or {}).items() if k != "token"}
            safe_event = {k: v for k, v in (raw.get("event") or {}).items() if k != "token"}
            sender = safe_event.get("sender")
            if isinstance(sender, dict) and "user_agent" in sender:
                # 只留手机/电脑的分类（reply_context.client），原始 UA 不落库。
                safe_event["sender"] = {k: v for k, v in sender.items() if k != "user_agent"}
            if (message.card_action or {}).get("card_type") == "credential":
                safe_event["action"] = {**(safe_event.get("action") or {}), "form_value": {}}
            message.raw = {**raw, "header": safe_header, "event": safe_event}
        return message
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        _log_dropped(raw, type(exc).__name__)
        return None
