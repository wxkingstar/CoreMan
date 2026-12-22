"""被 @ 时从飞书补拉群聊记录：平台只存得到机器人进群之后、收得到的消息。

刚把机器人拉进群就说「你看一下上面的情况」时，平台手里没有上文；没开旁听的机器人更是只有
@ 它的那些话。这里用机器人自己的身份读「获取会话历史消息」接口，进群之前的消息也读得到。
要应用权限 `im:message.group_msg`（旁听用的 `im:message.group_msg.include_bot:read` 不算，实测
返回 230027）；没有权限或读不到时返回 None，这一轮照旧。

要发 HTTP 请求，只能在开轮之前（没拿 bot 行锁时）调。
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json
from coreman.core.chat.group_observe import TEXT_LIMIT, Line
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot
from coreman.core.logging import failure_fields, get_logger
from coreman.core.platforms.feishu import FeishuClient, FeishuError
from coreman.core.platforms.feishu_content import mention_names, render

# 平台自己存的群聊记录不到这么多条，才去飞书补。
ENOUGH_LINES = 10
HISTORY_LIMIT = 30
HISTORY_WINDOW = timedelta(days=7)
TIMEOUT_SECONDS = 5
# 应用没有读群消息的权限：这么久之内不再试，免得每次 @ 都白跑一趟。
DENIED_CODE = 230027
DENIED_SECONDS = 600
_DENIED: dict[uuid.UUID, float] = {}
_ID = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")

log = get_logger(__name__)


async def fetch(
    bot: Bot,
    chat_id: str,
    cipher: Cipher,
    *,
    message_id: str,
    before: datetime,
    thread_id: str | None = None,
) -> list[Line] | None:
    """`message_id` 这条消息（`before` 时发的）之前的群聊记录，按时间排好；读不到返回 None。

    消息发在话题里时读这个话题：按群读只给得到话题的第一条。
    """
    if _DENIED.get(bot.id, 0) > time.monotonic() or not _ID.fullmatch(chat_id):
        return None
    try:
        credentials = decrypt_json(cipher, bot.credentials_enc, CREDENTIALS_AAD)
        app_id, secret = credentials.get("app_id"), credentials.get("app_secret")
    except Exception:  # noqa: BLE001 凭证坏了只是补不到记录
        return None
    if not isinstance(app_id, str) or not app_id or not isinstance(secret, str) or not secret:
        return None
    params = {
        "container_id_type": "thread" if thread_id else "chat",
        "container_id": thread_id or chat_id,
        "sort_type": "ByCreateTimeDesc",
        # 多取一些：系统消息、撤回的和本轮这条都要去掉。
        "page_size": "50",
        "card_msg_content_type": "user_card_content",
    }
    if not thread_id:
        # 话题不支持按时间取。接口只认秒，同一秒里更晚的消息下面再去掉。
        params["end_time"] = str(int(before.timestamp()) + 1)
        params["start_time"] = str(int((before - HISTORY_WINDOW).timestamp()))
    client = FeishuClient(app_id, secret)
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            body, names = await asyncio.gather(
                client.call("GET", "/open-apis/im/v1/messages", params=params),
                _members(client, chat_id),
            )
    except FeishuError as exc:
        if exc.code == DENIED_CODE:
            _DENIED[bot.id] = time.monotonic() + DENIED_SECONDS
        log.info("group_history_read_failed", code=exc.code)
        return None
    except Exception as exc:  # noqa: BLE001 网络、超时和畸形响应统一降级
        log.info("group_history_read_failed", **failure_fields(exc))
        return None
    finally:
        await client.aclose()
    data = body.get("data") if isinstance(body, dict) else None
    items = data.get("items") if isinstance(data, dict) else None
    return _lines(
        items if isinstance(items, list) else [],
        names,
        bot=bot,
        app_id=app_id,
        chat_id=chat_id,
        message_id=message_id,
        before=before,
    )


async def _members(client: FeishuClient, chat_id: str) -> dict[str, str]:
    """群成员的 open_id → 名字（只取第一页）。

    open_id 按应用区分，和通讯录里存的对不上，所以问群成员接口；问不到就叫「同事 N」。
    """
    try:
        body = await client.call(
            "GET",
            f"/open-apis/im/v1/chats/{chat_id}/members",
            params={"member_id_type": "open_id", "page_size": "100"},
        )
    except FeishuError as exc:
        log.info("group_history_members_failed", code=exc.code)
        return {}
    items = (body.get("data") or {}).get("items")
    return {
        str(item["member_id"]): str(item["name"])
        for item in (items if isinstance(items, list) else [])
        if isinstance(item, dict) and item.get("member_id") and item.get("name")
    }


def _lines(
    items: list[Any],
    names: dict[str, str],
    *,
    bot: Bot,
    app_id: str,
    chat_id: str,
    message_id: str,
    before: datetime,
) -> list[Line]:
    """接口返回的消息（从新到旧）→ 群聊记录（从早到晚）。"""
    kept: list[tuple[datetime, dict[str, Any], str]] = []
    for item in items:
        if not isinstance(item, dict) or item.get("deleted") or item.get("chat_id") != chat_id:
            continue
        kind = str(item.get("msg_type") or "")
        if kind == "system" or item.get("message_id") == message_id:
            continue
        try:
            at = datetime.fromtimestamp(int(item["create_time"]) / 1000, UTC)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if at > before or at < before - HISTORY_WINDOW:
            continue
        inner = item.get("body")
        rendered = render(
            kind,
            inner.get("content") if isinstance(inner, dict) else None,
            names=mention_names(item.get("mentions")),
        )
        text = rendered.text().strip() if rendered is not None else ""
        if not text and kind == "merge_forward":
            text = "[合并转发的聊天记录]"
        if text:
            kept.append((at, item, text[:TEXT_LIMIT]))
        if len(kept) == HISTORY_LIMIT:
            break
    aliases: dict[str, str] = {}
    lines: list[Line] = []
    for at, item, text in reversed(kept):
        raw = item.get("sender")
        sender: dict[str, Any] = raw if isinstance(raw, dict) else {}
        sid = str(sender.get("id") or "")
        is_app = sender.get("sender_type") == "app"
        if is_app and sid == app_id:
            lines.append(Line(at, bot.name, "self", text))
            continue
        label = None if is_app else names.get(sid)
        if label is None:
            prefix = "机器人" if is_app else "同事"
            count = sum(1 for alias in aliases.values() if alias.startswith(prefix))
            label = aliases.setdefault(sid, f"{prefix} {count + 1}")
        lines.append(Line(at, label, "bot" if is_app else "human", text))
    return lines
