"""OpenCode 驱动把轮内的错写在正文里、不带 x_relay_error：平台只能靠开头的标记认出来。"""

import json

import pytest

from coreman.core.relay.sse import FinishEvent, RelayErrorEvent, SseParser, TextDelta

# 与 relay-opencode 发出的帧逐字一致；那一侧的格式由驱动的 turn_error_text_test.go 核对。
ERROR_TEXT = "\n\n[opencode error] Go usage limit reached"


def frame(content: str, finish: str | None = None) -> str:
    choice = {
        "index": 0,
        "delta": {"role": "assistant", "content": content},
        "finish_reason": finish,
    }
    body = {"id": "r", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    return "data: " + json.dumps(body | {"choices": [choice]}, ensure_ascii=False)


def test_failed_model_call_is_an_error_not_part_of_the_answer() -> None:
    parser = SseParser("opencode")
    assert parser.feed_line(frame("查到一半")) == [TextDelta("查到一半")]
    assert not parser.saw_error
    assert parser.feed_line(frame(ERROR_TEXT)) == [RelayErrorEvent(ERROR_TEXT)]
    assert parser.saw_error and parser.counts["text"] == 1
    assert parser.feed_line(frame("", finish="error")) == [FinishEvent("error")]


@pytest.mark.parametrize("backend", ["claude", "codex", "antigravity"])
def test_other_backends_keep_the_same_words_as_text(backend: str) -> None:
    parser = SseParser(backend)
    assert parser.feed_line(frame(ERROR_TEXT)) == [TextDelta(ERROR_TEXT)]
    assert not parser.saw_error


def test_answer_that_only_mentions_the_tag_stays_text() -> None:
    # 回答里讲到这个标记（没有驱动加的空行开头）不是报错。
    said = "日志里的 [opencode error] 是驱动写的"
    parser = SseParser("opencode")
    assert parser.feed_line(frame(said)) == [TextDelta(said)]
    assert not parser.saw_error
