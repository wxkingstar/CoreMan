"""只在飞书群回复定稿后解析正文中明确写出的 @姓名。"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

from coreman.core.logging import get_logger
from coreman.core.platforms.feishu import FeishuError
from coreman.core.richtext.degrade import _prose_and_code

log = get_logger(__name__)

# 跳过引用、链接和邮箱。姓名要整段匹配，不能把「@王小明」发给「王小」。
_NAME = re.compile(
    r"^[ \t]*>.*|\[[^\[\]\n]*\]\([^\n)]*\)|https?://\S+|"
    r"(?<![^\s，。！？、：；,!:;（(*])@([\w·-]+)(?=$|[\s，。！？、：；,!:;）)*]|\.(?!\w))",
    re.M,
)


def _names(text: str) -> list[re.Match[str]]:
    # 只遮住代码，保留行和位置，避免把引用中行内代码后面的文字当作新的一行。
    masked = "".join(
        re.sub(r"[^\n]", " ", chunk) if code else chunk for code, chunk in _prose_and_code(text)
    )
    return [match for match in _NAME.finditer(masked) if match[1]]


async def resolve(
    call: Callable[..., Awaitable[dict[str, Any]]], chat: str, answer: str
) -> dict[str, str]:
    """以发消息的应用读全群，跨页重名、机器人、名单不全都不通知。"""
    matches: dict[str, set[str]] = {m[1]: set() for m in _names(answer)}
    if not matches:
        return {}
    people = dict.fromkeys(matches, "")
    params: dict[str, Any] = {"member_id_type": "open_id", "page_size": 100}
    try:
        async with asyncio.timeout(10):
            while True:
                result = await call(
                    "GET", f"/open-apis/im/v1/chats/{quote(chat, safe='')}/members", params=params
                )
                data = result.get("data") or {}
                for member in data.get("items") or []:
                    name = member.get("name")
                    if name in matches:
                        uid = member.get("member_id") or ""
                        matches[name].add("" if member.get("is_agent") else uid)
                if not data.get("has_more"):
                    break
                if not data.get("page_token"):
                    return people
                params = {**params, "page_token": data["page_token"]}
    except (FeishuError, TimeoutError) as exc:
        log.warning("feishu_reply_members_unavailable", error=type(exc).__name__)
        return people
    for name, ids in matches.items():
        if len(ids) != 1 or name.lower() in {"all", "所有人", "全体成员"}:
            continue
        uid = ids.pop()
        if re.fullmatch(r"ou_[a-zA-Z0-9_-]+", uid):
            people[name] = uid
    return people


def recipients(people: dict[str, str]) -> list[str]:
    return list(dict.fromkeys(uid for uid in people.values() if uid))


def render(text: str, people: dict[str, str], *, highlight: bool) -> str:
    """主卡原地更新可高亮。续卡、降级正文只写姓名，真实提醒由一条 post 负责。"""
    parts = []
    last = 0
    for match in _names(text):
        name = match[1]
        if name in people:
            uid = people[name]
            parts.append(text[last : match.start()])
            parts.append(f"<at id={uid}></at>" if highlight and uid else name)
            last = match.end()
    return "".join([*parts, text[last:]])


def render_cards(cards: list[dict[str, Any]], people: dict[str, str]) -> None:
    for index, card in enumerate(cards):
        for element in card["body"]["elements"]:
            if element.get("tag") == "markdown" and "@" in element["content"]:
                element["content"] = render(element["content"], people, highlight=index == 0)
