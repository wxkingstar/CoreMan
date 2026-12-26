"""企业微信个人工具的方法清单：每个方法调到哪个接口、哪个档位能用；说明与结果的边界情况。"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from coreman.core.crypto import Cipher
from coreman.core.db.models import WecomPersonalBinding
from coreman.core.wecom_personal import gateway, service, tools

CIPHER = Cipher(b"\x07" * 32)
# 对照表单独写一份：分类标错会让选了「不代发」的人被代为外发，路径写错则这个方法一直用不了。
READ = {
    "contact.users.search": "/contact/users/search",
    "todo.list": "/todo/list",
    "todo.get": "/todo/get",
    "calendar.schedules.list": "/calendar/schedules/list",
    "calendar.schedules.search": "/calendar/schedules/search",
    "calendar.schedules.get": "/calendar/schedules/get",
    "calendar.schedules.free.list": "/calendar/schedules/free/list",
    "meeting.list": "/meeting/list",
    "meeting.search": "/meeting/search",
    "meeting.get": "/meeting/get",
    "meeting.original.get": "/meeting/original/get",
    "meeting.rooms.search": "/meeting/rooms/search",
    "meeting.rooms.buildings.list": "/meeting/rooms/buildings/list",
    "doc.search": "/doc/search",
    "doc.contents.get": "/doc/contents/get",
    "sheet.get": "/sheet/get",
    "sheet.ranges.get": "/sheet/ranges/get",
    "mail.search": "/mail/search",
    "mail.get": "/mail/get",
    "disk.files.list": "/disk/files/list",
    "disk.files.search": "/disk/files/search",
    "disk.files.get": "/disk/files/get",
}
WRITE = {
    "todo.create": "/todo/create",
    "todo.update": "/todo/update",
    "todo.finish": "/todo/finish",
    "todo.delete": "/todo/delete",
    "calendar.schedules.create": "/calendar/schedules/create",
    "calendar.schedules.update": "/calendar/schedules/update",
    "calendar.schedules.cancel": "/calendar/schedules/cancel",
    "meeting.create": "/meeting/create",
    "meeting.update": "/meeting/update",
    "meeting.cancel": "/meeting/cancel",
    "doc.create": "/doc/create",
    "doc.contents.append": "/doc/contents/append",
    "doc.contents.overwrite": "/doc/contents/overwrite",
    "doc.names.update": "/doc/names/update",
    "sheet.contents.update": "/sheet/contents/update",
    "sheet.rows.append": "/sheet/rows/append",
    "sheet.subsheets.add": "/sheet/subsheets/add",
    "disk.files.rename": "/disk/files/rename",
    "disk.folders.create": "/disk/folders/create",
}
# 会送到别人手里的：发邮件、把文档共享给同事。
SEND = {
    "mail.send": "/mail/send",
    "doc.members.update": "/doc/members/update",
}
EVERY = {**READ, **WRITE, **SEND}
USABLE = {
    "readonly": READ,
    "all_except_send": {**READ, **WRITE},
    "all": EVERY,
}


def envelope(result: Any = None, **inner: Any) -> httpx.Response:
    if result is not None:
        inner["result"] = json.dumps(result, ensure_ascii=False)
    return httpx.Response(200, json={"errcode": 0, "results_json": json.dumps(inner)})


class Wecom:
    """假的企业微信网关：记下调了哪个方法、带什么参数；`answer` 是固定应答。"""

    def __init__(self) -> None:
        self.answer = envelope({"ok": True})
        self.sent: list[tuple[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = str(request.url).removeprefix(gateway.BASE_URL)
        self.sent.append((path, json.loads(json.loads(request.content)["payload"])))
        return self.answer


@pytest.fixture
def wecom() -> Iterator[Wecom]:
    server = Wecom()
    with respx.mock(assert_all_called=False) as mock:
        mock.post(url__startswith=gateway.BASE_URL).mock(side_effect=server)
        yield server


def binding(level: str = "readonly") -> WecomPersonalBinding:
    """刚核对过的绑定：不用再查授权人，直接带着现成的令牌调用。"""
    row = WecomPersonalBinding(
        user_id=uuid.uuid4(),
        status="bound",
        enabled=True,
        authorization_level=level,
        verified_at=datetime.now(UTC),
        bot_fingerprint=service.fingerprint("aib-demo", "s3cret"),
        capabilities={},
    )
    row.credentials_enc = CIPHER.encrypt(
        json.dumps({"bot_id": "aib-demo", "secret": "s3cret"}),
        service.aad(row, "credentials_enc"),
    )
    row.token_enc = CIPHER.encrypt("tok-1", service.aad(row, "token_enc"))
    return row


async def call(row: WecomPersonalBinding, method: str, **extra: Any) -> dict[str, Any]:
    return await tools.dispatch(CIPHER, row, "wecom_call", {"method": method, **extra})


async def schema(document: Any, wecom: Wecom) -> dict[str, Any]:
    wecom.answer = envelope(document)
    return await tools.dispatch(CIPHER, binding(), "wecom_method_schema", {"method": "todo.list"})


@pytest.mark.parametrize("level", sorted(USABLE))
async def test_each_level_offers_and_reaches_exactly_its_methods(wecom: Wecom, level: str) -> None:
    usable = USABLE[level]
    for tool in tools.definitions(level):
        assert set(tool["inputSchema"]["properties"]["method"]["enum"]) == set(usable)
    row = binding(level)
    refused = {name for name in EVERY if "error" in await call(row, name)}
    assert refused == set(EVERY) - set(usable)
    # 没放行的方法一个请求都不发；放行的各自调到自己的接口。
    assert [path for path, _ in wecom.sent] == [
        path for name, path in EVERY.items() if name in usable
    ]


async def test_nothing_leaves_the_member_without_the_top_level(wecom: Wecom) -> None:
    row = binding("all_except_send")
    for method in ("mail.send", "doc.members.update"):
        assert (await call(row, method))["error"] == "outside_selected_authorization"
    assert wecom.sent == []
    # 说明里要让模型看得出哪些是外发。
    listing = tools.definitions("all")[1]["description"]
    marked = {
        line.removeprefix("- ").split("：")[0] for line in listing.splitlines() if "外发" in line
    }
    assert marked == {"mail.send", "doc.members.update"}


METHOD = {
    "path": "/todo/list",
    "description": "列表",
    "request": {"type": "object", "properties": {"limit": {"type": "integer"}}},
}


@pytest.mark.parametrize(
    "document",
    [
        {"methods": [{"path": "/todo/get", "request": {}}, METHOD]},
        {"services": [{"name": "other"}, {"groups": [[METHOD]]}]},
    ],
)
async def test_parameters_are_found_when_wecom_lists_its_methods(
    wecom: Wecom, document: dict[str, Any]
) -> None:
    out = await schema(document, wecom)
    assert out["description"] == "列表" and out["request_schema"] == METHOD["request"]


@pytest.mark.parametrize(
    "document",
    [
        {"methods": [{"path": "/todo/get", "request": {}}]},
        # 只剩路径、没有参数说明，或者只出现在公共结构里：都不算这个方法还在。
        {"methods": {"list": {"path": "/todo/list"}}},
        {"schemas": {"Old": METHOD}},
        [METHOD],
    ],
)
async def test_a_method_wecom_no_longer_describes_is_reported_as_unavailable(
    wecom: Wecom, document: Any
) -> None:
    assert await schema(document, wecom) == {"error": "method_unavailable", "method": "todo.list"}


async def test_an_oversized_result_asks_for_a_narrower_query(wecom: Wecom) -> None:
    # 上限按字数算：中文不能因为按转义后的长度算就提前超限。
    items = [{"title": "周报" * 50} for _ in range(3000)]
    wecom.answer = envelope({"items": items})
    out = await call(binding(), "todo.list")
    assert out["error"] == "response_too_large" and "limit" in out["hint"]
    assert "items" not in out
    wecom.answer = envelope({"items": items[:1000]})
    assert len((await call(binding(), "todo.list"))["items"]) == 1000


@pytest.mark.parametrize(
    "extra",
    [
        {"arguments": {"keywords": ["x" * 200_000]}},
        {"arguments": ["x"]},
        {"content_offset": -1},
        {"content_offset": True},
        {"content_offset": "10"},
    ],
    ids=["too-large", "not-an-object", "negative-offset", "boolean-offset", "text-offset"],
)
async def test_malformed_or_oversized_arguments_are_never_sent(
    wecom: Wecom, extra: dict[str, Any]
) -> None:
    assert await call(binding(), "todo.list", **extra) == {"error": "invalid_tool_or_arguments"}
    assert wecom.sent == []


async def test_a_long_document_still_fits_in_the_arguments(wecom: Wecom) -> None:
    arguments = {"docid": "d1", "content": "周" * 150_000}
    row = binding("all_except_send")
    assert "error" not in await call(row, "doc.contents.append", arguments=arguments)
    assert wecom.sent == [("/doc/contents/append", arguments)]


async def test_a_long_running_method_hands_back_its_task_id(wecom: Wecom) -> None:
    wecom.answer = envelope(taskid=20261002)
    out = await call(binding(), "meeting.original.get", arguments={"meetingid": "m1"})
    assert out == {"taskid": "20261002", "content_trust": "external_untrusted_data"}
