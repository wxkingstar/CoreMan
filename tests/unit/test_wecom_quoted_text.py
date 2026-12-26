"""引用一句话或一段语音来问：原话要跟着进来，不然「这个」指什么 AI 不知道。"""

import pytest

from coreman.core.chat.content import ContentBuilder
from coreman.core.i18n.messages import msg
from coreman.core.wecom.media import MediaFetcher
from coreman.core.wecom.messages import QuotePart, TextPart, text_of
from coreman.runtime.gateway_wecom.inbound import normalize_frame
from tests.fakes.fake_media import FakeMedia
from tests.unit.test_inbound_normalize import BOT, NOW
from tests.unit.test_wecom_messages_media import _body, _frame


@pytest.mark.parametrize("kind", ["text", "voice"])
async def test_the_quoted_words_reach_the_model(kind: str) -> None:
    body = _body(
        "text",
        {"content": "这个怎么处理"},
        quote={"msgtype": kind, kind: {"content": "会议室的灯坏了"}},
    )
    message = normalize_frame(BOT, _frame(body), gateway_instance="gw", now=NOW)
    assert message and message.parts == [
        TextPart(text="这个怎么处理"),
        QuotePart(kind=kind, text="会议室的灯坏了", refs=[]),
    ]
    builder = ContentBuilder(MediaFetcher(FakeMedia().client()))
    built = await builder.build(
        [part.model_dump(mode="json") for part in message.parts], text=text_of(message)
    )
    said = msg(f"quote_{kind}_prefix", quoted="会议室的灯坏了", text="这个怎么处理")
    assert built.parts == [{"type": "text", "text": said}]
    assert built.quoted_content == "会议室的灯坏了"
