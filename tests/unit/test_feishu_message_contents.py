"""飞书消息里的图片、文件、代码和链接：网关取出来的，worker 要能下载到、模型要能看到。"""

from __future__ import annotations

import base64
import copy
import json

import httpx

from coreman.core.chat.content import BuiltContent, ContentBuilder
from coreman.core.platforms.feishu import FeishuClient
from coreman.core.platforms.feishu_media import FeishuMediaFetcher
from coreman.core.wecom.messages import InboundMessage, text_of
from coreman.runtime.gateway_feishu.inbound import normalize_event
from tests.unit.test_feishu_images import PNG
from tests.unit.test_feishu_inbound import KW, RAW

SHEET = b"region,orders\nnorth,12\n"
# 飞书按「消息编号 + 资源编号 + 类型」放行，三样对不上就取不到。
RESOURCES = {
    ("om1", "img_v3_first", "image"): PNG,
    ("om1", "img_v3_second", "image"): PNG,
    ("om1", "file_v3_sheet", "file"): SHEET,
}


def _received(kind: str, content: dict) -> InboundMessage:
    """私聊里发来一条消息，网关归一化之后的样子。"""
    raw = copy.deepcopy(RAW)
    raw["event"]["message"].update(
        chat_type="p2p", mentions=[], message_type=kind, content=json.dumps(content)
    )
    message = normalize_event(raw, **KW)
    assert message is not None
    return message


async def _for_the_model(message: InboundMessage) -> BuiltContent:
    """按这条消息去飞书取附件，拼成交给模型的内容。"""

    def feishu(request: httpx.Request) -> httpx.Response:
        if "access_token" in request.url.path:
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "synthetic", "expire": 7200}
            )
        *_, mid, _resources, key = request.url.path.split("/")
        data = RESOURCES.get((mid, key, request.url.params["type"]))
        return httpx.Response(200, content=data) if data else httpx.Response(400, json={})

    async with httpx.AsyncClient(
        base_url="https://open.feishu.cn", transport=httpx.MockTransport(feishu)
    ) as http:
        fetcher = FeishuMediaFetcher(
            FeishuClient("cli", "secret", http=http), message_id=message.message_id
        )
        return await ContentBuilder(fetcher, platform="feishu").build(
            [part.model_dump() for part in message.parts], text=text_of(message)
        )


def _data_uri(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


async def test_pictures_sent_together_with_text_reach_the_model_in_order():
    message = _received(
        "post",
        {
            "title": "",
            "content": [
                [{"tag": "text", "text": "改之前", "style": []}],
                [{"tag": "img", "image_key": "img_v3_first", "width": 300, "height": 200}],
                [{"tag": "text", "text": "改之后", "style": []}],
                [{"tag": "img", "image_key": "img_v3_second", "width": 300, "height": 200}],
            ],
        },
    )
    assert [part.model_dump() for part in message.parts] == [
        {"type": "text", "text": "改之前"},
        {
            "type": "image",
            "ref": {"message_id": "om1", "file_key": "img_v3_first", "type": "image"},
        },
        {"type": "text", "text": "改之后"},
        {
            "type": "image",
            "ref": {"message_id": "om1", "file_key": "img_v3_second", "type": "image"},
        },
    ]
    built = await _for_the_model(message)
    picture = {"type": "image_url", "image_url": {"url": _data_uri("image/png", PNG)}}
    assert built.failed is None
    assert built.parts == [
        {"type": "text", "text": "改之前"},
        picture,
        {"type": "text", "text": "改之后"},
        picture,
    ]


async def test_a_file_sent_on_its_own_reaches_the_model_with_its_name():
    message = _received("file", {"file_key": "file_v3_sheet", "file_name": "orders.csv"})
    assert [part.model_dump() for part in message.parts] == [
        {
            "type": "file",
            "ref": {"message_id": "om1", "file_key": "file_v3_sheet", "type": "file"},
            "filename": "orders.csv",
        }
    ]
    # 网关已经取到文件，不用 worker 再把这条消息读一遍。
    assert "self_render" not in message.reply_context
    built = await _for_the_model(message)
    assert built.failed is None and built.message_type == "file"
    [prompt, attached] = built.parts
    assert "orders.csv" in prompt["text"]
    assert attached == {
        "type": "file_url",
        "file_url": {"url": _data_uri("text/csv", SHEET), "filename": "orders.csv"},
    }


async def test_code_blocks_and_links_in_a_formatted_message_are_kept():
    code = "def total(rows):\n    return sum(rows)"
    # 直接粘贴的网址：显示的文字就是网址本身。
    url = "https://example.com/spec/42"
    message = _received(
        "post",
        {
            "title": "",
            "content": [
                [
                    {"tag": "text", "text": "按这份说明", "style": []},
                    {"tag": "a", "href": url, "text": url, "style": []},
                    {"tag": "text", "text": "改这段代码", "style": []},
                ],
                [{"tag": "code_block", "language": "PYTHON", "text": code}],
            ],
        },
    )
    built = await _for_the_model(message)
    assert built.failed is None
    [only] = built.parts
    positions = [only["text"].find(piece) for piece in ("按这份说明", url, "改这段代码", code)]
    assert -1 not in positions and positions == sorted(positions)
