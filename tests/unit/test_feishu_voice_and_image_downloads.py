"""飞书语音与进入会话事件的归一化；回复里的网络图片下载不到、或指向内网时退回链接。"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncIterator

import httpx
import pytest

from coreman.core.wecom.messages import AudioPart
from coreman.runtime.gateway_feishu import images
from coreman.runtime.gateway_feishu.images import RemoteImages
from coreman.runtime.gateway_feishu.inbound import normalize_event
from tests.unit.test_feishu_images import PNG, Uploads
from tests.unit.test_feishu_inbound import KW, RAW

URL = "https://oss.example/a.png"


# ---------------------------------------------------------------- 语音、进入会话


@pytest.mark.parametrize(
    ("content", "ref"),
    [
        (
            {"file_key": "file_v3_voice", "duration": 2300},
            {"message_id": "om1", "file_key": "file_v3_voice", "type": "file"},
        ),
        # 事件里没带音频编号：消息照收，由 worker 告诉他没识别出来，不能当没收到。
        ({"duration": 2300}, {}),
    ],
)
def test_voice_message_carries_what_is_needed_to_download_it(content, ref):
    raw = copy.deepcopy(RAW)
    raw["event"]["message"].update(
        chat_type="p2p", mentions=[], message_type="audio", content=json.dumps(content)
    )
    message = normalize_event(raw, **KW)
    assert message is not None and message.chat_type == "single"
    [part] = message.parts
    assert isinstance(part, AudioPart) and part.ref == ref
    assert "self_render" not in message.reply_context


@pytest.mark.parametrize(
    ("event_type", "chat_type"),
    [
        ("im.chat.member.bot.added_v1", "group"),
        ("im.chat.access_event.bot_p2p_chat_entered_v1", "single"),
    ],
)
def test_entering_a_chat_is_an_event_of_its_own(event_type, chat_type):
    raw = {
        "header": {"app_id": "cli_a", "event_type": event_type, "event_id": "ev9"},
        "event": {"chat_id": "oc9", "operator_id": {"user_id": "employee"}},
    }
    message = normalize_event(raw, **KW)
    assert message is not None
    assert (message.kind, message.chat_type, message.chat_id) == ("enter_chat", chat_type, "oc9")
    assert message.message_id == "welcome:ev9"
    assert message.sender.platform_user_id == "employee"
    # 没有会话、没有事件编号的认不出是哪一次进入，不收。
    for missing in ({**raw, "event": {}}, {**raw, "header": {**raw["header"], "event_id": ""}}):
        assert normalize_event(missing, **KW) is None


# ---------------------------------------------------------------- 图片下载


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("synthetic"), httpx.ReadTimeout("synthetic"), None],
    ids=["unreachable", "read-timeout", "too-slow-overall"],
)
async def test_image_that_cannot_be_downloaded_stays_a_link(monkeypatch, failure):
    fetched = []

    async def handle(request: httpx.Request) -> httpx.Response:
        fetched.append(str(request.url))
        if failure is None:
            await asyncio.Event().wait()  # 迟迟下不完：靠总时限停下来
        raise failure

    monkeypatch.setattr(images, "FETCH_SECONDS", 0.05 if failure is None else 5.0)
    upload = Uploads()
    remote = RemoteImages(upload, transport=httpx.MockTransport(handle))
    text = f"图表：\n![图表]({URL})\n完成"
    async with asyncio.timeout(5):
        assert await remote.localize(text) == text
        # 改发普通消息时还会再处理一遍正文：不再撞同一张图。
        assert await remote.localize(text) == text
    assert fetched == [URL] and upload.calls == []


@pytest.fixture
async def internal_image() -> AsyncIterator[tuple[str, list[str]]]:
    """本机上一个真的能返回 PNG 的服务，记下收到的请求。"""
    requests: list[str] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        requests.append((await reader.readuntil(b"\r\n\r\n")).split(b"\r\n", 1)[0].decode())
        head = f"HTTP/1.1 200 OK\r\ncontent-length: {len(PNG)}\r\nconnection: close\r\n\r\n"
        writer.write(head.encode() + PNG)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    async with server:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/a.png", requests


async def test_images_are_fetched_from_public_addresses_only_by_default(internal_image):
    url, requests = internal_image
    upload = Uploads()
    assert await RemoteImages(upload).key_for(url) is None
    assert requests == [] and upload.calls == []
    # 对照：这个地址本身取得到，拦下它的是默认的出口限制。
    unrestricted = RemoteImages(upload, transport=httpx.AsyncHTTPTransport())
    assert await unrestricted.key_for(url) == "img_v3_1"
    assert requests == ["GET /a.png HTTP/1.1"]
