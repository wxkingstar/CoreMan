"""企微一条流式消息放不下时留什么：正文从头开始读，思考过程看最新的。"""

from datetime import UTC, datetime

import pytest

from coreman.core.i18n.messages import msg
from coreman.core.wecom.stream_render import MAX_CONTENT_BYTES, StreamView, render_wecom_stream

NOW = datetime(2026, 9, 11, tzinfo=UTC)
LINK = "https://coreman.example.com/session/1"
# 每一行都不一样，才看得出留下的是哪一段。
LINES = [f"第{number:05d}行" for number in range(3000)]
LONG = "\n".join(LINES)


def view(*, thinking: str = "", text: str = "", finished: bool, link: str | None) -> StreamView:
    return StreamView(
        thinking_md=thinking,
        pending_text=text,
        final_text=text if finished else None,
        is_complete=finished,
        running_since=NOW,
        session_url=link,
    )


@pytest.mark.parametrize("thinking", ["", "先查一下资料"], ids=["no_thinking", "with_thinking"])
@pytest.mark.parametrize("finished", [True, False], ids=["finished", "still_writing"])
def test_an_overlong_answer_keeps_its_beginning(finished: bool, thinking: str) -> None:
    out = render_wecom_stream(view(thinking=thinking, text=LONG, finished=finished, link=LINK), NOW)
    # 思考过程先让位，把地方全留给正文；后半段靠末尾的链接去看。
    ending = ("" if finished else msg("running_indicator")) + msg("truncated_suffix", url=LINK)
    assert out.endswith(ending)
    body = out.removesuffix(ending)
    assert body.startswith(LINES[0]) and LONG.startswith(body)
    assert MAX_CONTENT_BYTES - 4 < len(out.encode()) <= MAX_CONTENT_BYTES


@pytest.mark.parametrize("text", ["", "结论在这里"], ids=["thinking_only", "with_answer"])
def test_an_overlong_thinking_keeps_its_latest_part(text: str) -> None:
    out = render_wecom_stream(view(thinking=LONG, text=text, finished=bool(text), link=None), NOW)
    head = f"<think>\n{msg('thinking_truncated')}\n"
    ending = f"\n</think>\n\n{text}" if text else ""
    assert out.startswith(head) and out.endswith(ending)
    kept = out.removeprefix(head).removesuffix(ending)
    assert kept.endswith(LINES[-1]) and LONG.endswith(kept)
    assert MAX_CONTENT_BYTES - 4 < len(out.encode()) <= MAX_CONTENT_BYTES
