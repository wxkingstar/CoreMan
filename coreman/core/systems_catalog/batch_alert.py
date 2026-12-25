"""大批量写入提醒：一批的项数超过阈值时，开始执行的那一刻向管理员配置的 Webhook 发一次。

消息格式由管理员写成 JSON 模板，`{{变量}}` 只在字符串里替换，所以同一套机制能对接任何收 JSON 的
服务。地址和请求头加密保存，不进出站箱、返回值和审计；出站箱里只有批次的元数据，没有写入内容。
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox
from coreman.core.config import get_settings
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    BusinessSystem,
    InteractionState,
    OutboxItem,
    Setting,
    User,
)
from coreman.core.notifications import NotificationError, NotificationSkipped
from coreman.core.relay.safe_transport import RegisteredTransport, validate_host

SETTING = "batch_alert"
CHANNEL = "batch_alert"
URL_AAD = "batch_alert.url"
HEADERS_AAD = "batch_alert.headers"
DEFAULT_THRESHOLD = 1000
DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_TEMPLATE = """{
  "text": "大批量写入开始：{{system_name}} {{count}} 项\\n操作：{{operation_summary}}\\n执行：{{bot_name}}，{{user_name}} 确认\\n{{url}}"
}"""  # noqa: E501
VARIABLES = (
    "count",
    "threshold",
    "interval",
    "system_name",
    "operation_id",
    "operation_summary",
    "bot_name",
    "user_name",
    "started_at",
    "url",
)
RESPONSE_MAX = 65536
_PLACEHOLDER = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")
_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,100}")
# 由 HTTP 客户端决定的请求头，自定义会让请求出错或发错地方。
_RESERVED_HEADERS = {"host", "content-length", "content-type", "transfer-encoding", "connection"}


def validate_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and not parsed.username
            and not parsed.password
            and not parsed.fragment
            and parsed.port != 0
            and url.isascii()
            and not any(c.isspace() or ord(c) < 32 for c in url)
        )
        if valid:
            validate_host(str(parsed.hostname))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("请输入有效的 HTTPS 地址，不能带账号密码，也不能指向本机")
    return url


def origin(url: str) -> tuple[str, int]:
    parsed = urlsplit(url)
    return str(parsed.hostname), parsed.port or 443


def validate_header(name: str, value: str | None) -> None:
    if not _HEADER_NAME.fullmatch(name) or name.lower() in _RESERVED_HEADERS:
        raise ValueError(f"请求头名称不可用：{name[:100]}")
    if value is not None and (not value or not value.isascii() or not value.isprintable()):
        raise ValueError(f"请求头 {name} 的值只能是一行英文字符，不能为空")


def validate_template(template: str) -> str:
    try:
        parsed = json.loads(template)
    except (ValueError, RecursionError) as exc:
        raise ValueError("消息模板不是有效的 JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("消息模板最外层必须是 JSON 对象")
    unknown = sorted(set(_PLACEHOLDER.findall(template)) - set(VARIABLES))
    if unknown:
        raise ValueError(f"消息模板里有不认识的变量：{'、'.join(unknown)[:200]}")
    return template


def render(template: str, values: dict[str, str]) -> Any:
    """先解析 JSON 再替换字符串里的变量：值里的引号、换行不会破坏消息结构。"""

    def fill(node: Any) -> Any:
        if isinstance(node, str):
            return _PLACEHOLDER.sub(lambda found: values.get(found[1], ""), node)
        if isinstance(node, list):
            return [fill(item) for item in node]
        if isinstance(node, dict):
            return {key: fill(item) for key, item in node.items()}
        return node

    return fill(json.loads(template))


def _interval_text(interval_ms: int) -> str:
    return f"{interval_ms:,} 毫秒" if interval_ms else "不限速"


def _time_text(at: datetime, timezone: str) -> str:
    return at.astimezone(ZoneInfo(timezone)).strftime("%Y-%m-%d %H:%M")


def _page_url() -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/batches"


def sample(threshold: int, timezone: str, now: datetime) -> dict[str, str]:
    """「发送测试」用的示例值。"""
    return {
        "count": f"{threshold + 1:,}",
        "threshold": f"{threshold:,}",
        "interval": _interval_text(0),
        "system_name": "示例系统（测试）",
        "operation_id": "updateItem",
        "operation_summary": "这是一条测试提醒，没有执行任何写入",
        "bot_name": "示例员工",
        "user_name": "示例用户",
        "started_at": _time_text(now, timezone),
        "url": _page_url(),
    }


async def on_start(session: AsyncSession, state: InteractionState, now: datetime) -> None:
    """批次开始执行：超过阈值就排一条提醒，与批次开跑同一事务，每批最多一条。"""
    setting = await session.get(Setting, SETTING)
    if setting is None or not setting.value["enabled"]:
        return
    meta = state.state
    count, threshold = int(meta["count"]), int(setting.value["threshold"])
    if count <= threshold:
        return
    system = await session.get(BusinessSystem, meta["system"])
    bot = await session.get(Bot, state.bot_id)
    user = await session.get(User, uuid.UUID(str(meta["user_id"])))
    await outbox.add(
        session,
        bot_id=None,
        platform="webhook",
        kind="notify",
        dedupe_key=f"batch-alert:{state.id}",
        target={"channel": CHANNEL},
        payload={
            "values": {
                "count": f"{count:,}",
                "threshold": f"{threshold:,}",
                "interval": _interval_text(system.batch_interval_ms if system else 0),
                "system_name": str(meta.get("system_name") or meta["system"]),
                "operation_id": str(meta["operation_id"]),
                "operation_summary": str(meta.get("summary") or meta["operation_id"]),
                "bot_name": bot.name if bot else "",
                "user_name": user.display_name if user else "",
                "started_at": _time_text(now, str(setting.value["timezone"])),
                "url": _page_url(),
            }
        },
    )


async def post(url: str, headers: dict[str, str], body: Any) -> tuple[int, str]:
    """发出去，返回状态码和响应正文（最多 64 KB）。"""
    host, port = origin(validate_url(url))
    async with httpx.AsyncClient(
        transport=RegisteredTransport(host, port, scheme="https"),
        trust_env=False,
        follow_redirects=False,
        timeout=15,
    ) as client:
        async with client.stream("POST", url, headers=headers, json=body) as response:
            raw = b""
            async for part in response.aiter_bytes():
                raw += part
                if len(raw) > RESPONSE_MAX:
                    break
            return response.status_code, raw[:RESPONSE_MAX].decode("utf-8", "replace")


def refusal(status: int, text: str) -> str | None:
    """没有被接收时的原因（不带响应正文，里面可能有凭证）；None 表示已接收。

    群机器人被拒绝时也返回 200，错误码在正文的 `errcode` 或 `code` 里。
    """
    if not 200 <= status < 300:
        return f"HTTP {status}"
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if isinstance(data, dict):
        for key in ("errcode", "code"):
            code = data.get(key)
            if isinstance(code, int) and code != 0 and not 200 <= code < 300:
                return f"错误码 {code}"
    return None


def unseal(cipher: Cipher, value: dict[str, Any]) -> tuple[str, dict[str, str]]:
    url = cipher.decrypt(value["url_enc"], URL_AAD) if value.get("url_enc") else ""
    sealed = value.get("headers_enc")
    return url, json.loads(cipher.decrypt(sealed, HEADERS_AAD)) if sealed else {}


async def deliver(session: AsyncSession, item: OutboxItem, cipher: Cipher) -> None:
    setting = await session.get(Setting, SETTING)
    if setting is None or not setting.value["enabled"]:
        raise NotificationSkipped("大批量提醒已关闭")
    url, headers = unseal(cipher, setting.value)
    body = render(setting.value["template"], item.payload["values"])
    if reason := refusal(*await post(url, headers, body)):
        raise NotificationError(f"大批量提醒没有被接收（{reason}）")
