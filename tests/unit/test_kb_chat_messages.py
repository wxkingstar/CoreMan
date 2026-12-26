"""知识库的群对话与飞书的两处对接：查一个群是不是外部群，把收到的原始消息还原成人说的话。"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot
from coreman.core.kb import chats
from coreman.runtime.gateway_feishu.inbound import normalize_event

CIPHER = Cipher(b"\x07" * 32)
# 「获取群信息」接口的返回：user_count 是字符串，external 是布尔。
CHAT = {
    "name": "订单对接",
    "description": "",
    "chat_mode": "group",
    "chat_type": "private",
    "external": False,
    "user_count": "5",
    "bot_count": "2",
}


def employee(platform: str = "feishu", **credentials: str) -> Bot:
    data = credentials or {"app_id": "cli_demo", "app_secret": "demo-secret"}
    return Bot(platform=platform, credentials_enc=CIPHER.encrypt(json.dumps(data), CREDENTIALS_AAD))


class Feishu:
    """假的飞书开放平台：换令牌照常给，查群按用例给的回应。"""

    def __init__(self) -> None:
        self.reply: Callable[[], Any] = lambda: httpx.Response(200, json={"code": 0, "data": CHAT})
        self.lookups: list[httpx.Request] = []
        self.clients: list[httpx.AsyncClient] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "open.feishu.cn"
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            assert json.loads(request.content) == {
                "app_id": "cli_demo",
                "app_secret": "demo-secret",
            }
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "t-demo", "expire": 7200}
            )
        self.lookups.append(request)
        out = self.reply()
        return await out if asyncio.iscoroutine(out) else out


@pytest.fixture
def feishu(monkeypatch: pytest.MonkeyPatch) -> Feishu:
    fake = Feishu()
    real = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        made = real(**{**kwargs, "transport": httpx.MockTransport(fake)})
        fake.clients.append(made)
        return made

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return fake


@pytest.mark.parametrize(("external", "reason"), [(False, None), (True, "external")])
async def test_group_facts_come_from_what_feishu_reports(
    feishu: Feishu, external: bool, reason: str | None
) -> None:
    feishu.reply = lambda: httpx.Response(
        200, json={"code": 0, "data": {**CHAT, "external": external}}
    )

    info = await chats.lookup(CIPHER, employee(), "oc_demo")

    assert info == chats.Info(name="订单对接", external=external, humans=5)
    assert chats.verdict(info, chats.DEFAULT_KEYWORDS) == reason
    (asked,) = feishu.lookups
    assert (asked.method, asked.url.path) == ("GET", "/open-apis/im/v1/chats/oc_demo")
    # 用的是群里这位员工自己的应用身份。
    assert asked.headers["Authorization"] == "Bearer t-demo"
    assert [client.is_closed for client in feishu.clients] == [True]


@pytest.mark.parametrize(
    "response",
    [
        # 员工已经不在群里：飞书报业务错误码。
        httpx.Response(400, json={"code": 232011, "msg": "Operator can NOT be out of the chat."}),
        httpx.Response(502, text="bad gateway"),
        httpx.Response(200, json={"code": 0}),
        # 判断要用的两项缺一不可，类型不对也不猜。
        httpx.Response(200, json={"code": 0, "data": {**CHAT, "external": None}}),
        httpx.Response(200, json={"code": 0, "data": {**CHAT, "external": "false"}}),
        httpx.Response(200, json={"code": 0, "data": {**CHAT, "user_count": None}}),
        httpx.Response(200, json={"code": 0, "data": {**CHAT, "user_count": "many"}}),
    ],
    ids=["left", "gateway", "empty", "no-external", "text-external", "no-count", "bad-count"],
)
async def test_a_group_feishu_cannot_describe_is_not_guessed(
    feishu: Feishu, response: httpx.Response
) -> None:
    feishu.reply = lambda: response

    info = await chats.lookup(CIPHER, employee(), "oc_demo")

    assert info is None and len(feishu.lookups) == 1
    assert chats.verdict(info, ()) == "unknown"
    assert [client.is_closed for client in feishu.clients] == [True]


async def test_a_lookup_that_hangs_is_given_up(
    feishu: Feishu, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chats, "LOOKUP_SECONDS", 0.2)
    feishu.reply = lambda: asyncio.Event().wait()

    # 外层只兜住「没有时限」的情况，正常走不到。
    info = await asyncio.wait_for(chats.lookup(CIPHER, employee(), "oc_demo"), timeout=3)

    assert info is None and len(feishu.lookups) == 1
    assert [client.is_closed for client in feishu.clients] == [True]


async def test_groups_that_cannot_be_asked_about_send_nothing(feishu: Feishu) -> None:
    wecom = employee("wecom", bot_id="demo", secret="demo-secret")
    broken = Bot(platform="feishu", credentials_enc="not-a-sealed-value")

    for cipher, bot in ((CIPHER, wecom), (None, employee()), (CIPHER, broken)):
        assert await chats.lookup(cipher, bot, "oc_demo") is None

    assert feishu.clients == []


def stored(message_type: str, content: dict[str, Any]) -> dict[str, Any]:
    """一条群消息经网关收下之后，落在入站事件里的样子。"""
    raw = {
        "header": {"app_id": "cli_demo", "event_type": "im.message.receive_v1", "event_id": "ev"},
        "event": {
            "sender": {
                "sender_type": "user",
                "sender_id": {"user_id": "u1", "open_id": "ou_1"},
            },
            "message": {
                "message_id": "om_1",
                "chat_id": "oc_demo",
                "chat_type": "group",
                "message_type": message_type,
                "content": json.dumps(content, ensure_ascii=False),
                "mentions": [
                    {"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "调度员"},
                    {"key": "@_user_2", "id": {"open_id": "ou_2"}, "name": "王小明"},
                ],
            },
        },
    }
    message = normalize_event(
        raw,
        bot_id=uuid.uuid4(),
        app_id="cli_demo",
        bot_open_id="ou_bot",
        gateway_instance="gateway",
        now=datetime(2026, 11, 28, tzinfo=UTC),
    )
    assert message is not None
    return message.model_dump(mode="json")


def test_a_text_message_names_the_people_it_mentions() -> None:
    payload = stored("text", {"text": "@_user_1 退款口径以后找 @_user_2 定"})

    assert chats.message_text(payload) == "@调度员 退款口径以后找 @王小明 定"


def test_a_rich_text_message_keeps_its_mentions_and_links() -> None:
    payload = stored(
        "post",
        {
            "title": "接口约定",
            "content": [
                [
                    {"tag": "at", "user_id": "@_user_2", "user_name": "王小明"},
                    {"tag": "text", "text": " 负责维护"},
                    {"tag": "a", "text": "接口文档", "href": "https://example.com/docs/api"},
                ],
                [{"tag": "text", "text": "改之前先在群里说"}],
            ],
        },
    )

    assert chats.message_text(payload) == (
        "接口约定\n@王小明 负责维护[接口文档](https://example.com/docs/api)\n改之前先在群里说"
    )


def test_a_message_whose_original_cannot_be_read_falls_back_to_the_parsed_text() -> None:
    payload = stored("text", {"text": "退款要走审批"})
    broken = copy.deepcopy(payload)
    broken["raw"]["event"]["message"]["content"] = '{"text": "退款要'

    assert chats.message_text(payload) == "退款要走审批"
    assert chats.message_text(broken) == "退款要走审批"
