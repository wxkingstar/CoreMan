"""附件拿不到时：这句话主要就是说附件的，请他重发；只是被引用的，照常回答。"""

import pytest

from coreman.core.chat.content import ContentBuilder
from coreman.core.i18n.messages import msg
from coreman.core.wecom.media import MediaFetcher
from tests.fakes.fake_media import FakeMedia

KEY = "ab" * 32
PDF = b"%PDF-1.7 x"


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _file(url: str | None, filename: str | None = None) -> dict:
    ref = {"url": url, "aeskey": KEY} if url else {}
    return {"type": "file", "ref": ref, "filename": filename}


def _quote(kind: str, text: str | None = None, **fields: object) -> dict:
    return {"type": "quote", "kind": kind, "text": text, "refs": [], **fields}


@pytest.fixture
def media() -> FakeMedia:
    return FakeMedia()


@pytest.fixture
def builder(media: FakeMedia) -> ContentBuilder:
    return ContentBuilder(MediaFetcher(media.client()))


async def test_words_with_a_file_that_cannot_be_fetched_ask_for_it_again(
    builder: ContentBuilder, media: FakeMedia
) -> None:
    """「帮我看看这个表」而表没下来：不能让模型对着空气回答。"""
    good = media.add("/good", PDF, aeskey=KEY)
    gone = media.add("/gone", PDF, aeskey=KEY, status=404)
    ask = "帮我看看这两个表"
    built = await builder.build([_text(ask), _file(good), _file(gone, "b.pdf")], text=ask)
    reason = msg("media_reason_download_failed")
    assert built.failed == msg("media_file_failed", error=reason)
    assert built.failed_code == "media_failed"
    assert built.parts == [] and built.file_info is None and built.message_type == "mixed"


async def test_words_quoting_text_with_a_lost_file_also_ask_for_it_again(
    builder: ContentBuilder, media: FakeMedia
) -> None:
    """引用文字再附一个文件：附件是这一轮自己的，不是上下文。"""
    gone = media.add("/gone", PDF, aeskey=KEY, status=500)
    parts = [_text("按这个核对"), _file(gone, "a.pdf"), _quote("text", "上周的口径")]
    built = await builder.build(parts, text="按这个核对")
    assert built.failed_code == "media_failed" and built.parts == []


async def test_a_file_the_platform_never_gave_is_named_to_the_model(
    builder: ContentBuilder, media: FakeMedia
) -> None:
    """平台没给下载地址（不是下载失败）：告诉模型缺了哪个文件，其余内容照常处理。"""
    good = media.add("/good", PDF, aeskey=KEY)
    built = await builder.build(
        [_text("比较"), _file(None, "旧表.xlsx"), _file(None), _file(good, "新表.pdf")],
        text="比较",
    )
    assert built.failed is None
    assert [p.get("text") for p in built.parts[:3]] == [
        "比较",
        msg("media_file_missing", name="旧表.xlsx"),
        msg("media_file_missing", name=msg("unknown_filename")),
    ]
    assert built.parts[-1]["file_url"]["filename"] == "新表.pdf"
    assert built.file_info and built.file_info["filename"] == "新表.pdf"


async def test_a_quoted_image_that_is_gone_does_not_end_the_turn(
    builder: ContentBuilder, media: FakeMedia
) -> None:
    gone = media.add("/gone", b"\x89PNG", aeskey=KEY, status=404)
    quote = _quote("image", refs=[{"url": gone, "aeskey": KEY}])
    built = await builder.build([_text("这是啥"), quote], text="这是啥")
    assert media.hits == ["/gone"]
    assert (built.failed, built.failed_code) == (None, None)
    assert built.parts == [_text(msg("quote_image_prefix", text="这是啥"))]
    assert built.message_type == "quote_image"


@pytest.mark.parametrize("named", [True, False])
async def test_a_quoted_file_that_is_gone_keeps_its_name(
    builder: ContentBuilder, media: FakeMedia, named: bool
) -> None:
    gone = media.add("/gone", PDF, aeskey=KEY, status=404)
    ref = {"url": gone, "aeskey": KEY, **({"filename": "季报.pdf"} if named else {})}
    built = await builder.build([_text("总结"), _quote("file", refs=[ref])], text="总结")
    assert media.hits == ["/gone"]
    assert (built.failed, built.failed_code) == (None, None)
    name = "季报.pdf" if named else msg("unknown_filename")
    assert built.parts == [_text(msg("quote_file_prefix", name=name, text="总结"))]
    assert built.message_type == "quote_file" and built.file_info is None


async def test_a_forward_or_card_sent_to_the_employee_is_not_called_a_quote(
    builder: ContentBuilder,
) -> None:
    """用户直接发来的卡片、合并转发也走引用这条路读成文字：前缀要说是他发来的，不是引用。"""
    sent = msg("self_render_prefix", quoted="发票 3 张", text="核对一下")
    quoted = msg("quote_text_prefix", quoted="发票 3 张", text="核对一下")
    ask = [_text("核对一下")]
    card = await builder.build([*ask, _quote("text", "发票 3 张", self=True)], text="核对一下")
    assert card.parts == [_text(sent)] and card.quoted_content == "发票 3 张"
    items = [{"msgtype": "text", "text": {"content": "发票 3 张"}}]
    refs = [{"msg_item": items}]
    forward = await builder.build([*ask, _quote("mixed", refs=refs, self=True)], text="核对一下")
    assert forward.parts == [_text(sent)] and forward.quoted_content == "发票 3 张"
    other = await builder.build([*ask, _quote("text", "发票 3 张")], text="核对一下")
    assert other.parts == [_text(quoted)] and quoted != sent
