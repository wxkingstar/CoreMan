"""飞书事件进门：多久没落库就让平台重推，坏事件丢掉不重推，@ 别人的占位符留着。"""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import json
from collections.abc import Coroutine
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from coreman.runtime.gateway_feishu import channel as channel_module
from coreman.runtime.gateway_feishu.channel import DurableChannel
from coreman.runtime.gateway_feishu.inbound import normalize_event
from tests.unit.test_feishu_inbound import KW, RAW

# ---------------------------------------------------------------- 应答时限


class Commit:
    """一次要 `seconds` 秒才落库完的回调；时间是假的，不真等。"""

    def __init__(self, seconds: float) -> None:
        self.seconds, self.cancelled = seconds, False

    def result(self, timeout: float | None = None) -> None:
        if timeout is not None and timeout < self.seconds:
            raise concurrent.futures.TimeoutError

    def cancel(self) -> None:
        self.cancelled = True


@pytest.mark.parametrize(
    ("seconds", "acked"), [(1.5, True), (3.0, False)], ids=["statement_limit", "ack_window"]
)
async def test_an_event_not_stored_within_the_ack_window_is_left_for_redelivery(
    monkeypatch: pytest.MonkeyPatch, seconds: float, acked: bool
) -> None:
    """飞书等应答约 3 秒，过了就当没收到、再推一遍：落库没赶上要自己先报错并停掉那次落库，
    不能晚了还应答。单条语句最多跑 1.5 秒（见 child.run_child），这么久还在正常范围里。"""
    commit = Commit(seconds)

    def schedule(work: Coroutine[Any, Any, object], _loop: object) -> Commit:
        work.close()
        return commit

    async def accept(raw: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(
        channel_module,
        "asyncio",
        SimpleNamespace(
            get_running_loop=asyncio.get_running_loop, run_coroutine_threadsafe=schedule
        ),
    )
    # 时限不传：线上的两种子进程都用默认值。
    channel = DurableChannel(accept=accept, app_id="cli_test", app_secret="synthetic")
    push = asyncio.to_thread(channel._on_p2_im_message_receive_v1, {})
    if acked:
        await push
    else:
        with pytest.raises(RuntimeError, match="redelivery required"):
            await push
    assert commit.cancelled is not acked


# ---------------------------------------------------------------- 坏事件


def _private(**message: Any) -> dict[str, Any]:
    raw = copy.deepcopy(RAW)
    raw["event"]["message"].update(chat_type="p2p", mentions=[], **message)
    return raw


def _broken(kind: str) -> dict[str, Any]:
    raw = _private()
    if kind == "AttributeError":
        raw["event"]["sender"]["sender_id"] = "employee"
    elif kind == "TypeError":
        raw["event"]["message"]["mentions"] = 7
    else:
        raw["event"]["sender"]["sender_id"]["open_id"] = {"id": "ou_employee"}
    return raw


@pytest.mark.parametrize("reason", ["AttributeError", "TypeError", "ValidationError"])
def test_a_malformed_event_is_dropped_and_logged_instead_of_failing(reason: str) -> None:
    """抛出去的话这条事件不会被应答，飞书会一直重推同一条坏的。"""
    with capture_logs() as logs:
        assert normalize_event(_broken(reason), **KW) is None
    # 只记类型和编号，不记内容。
    assert logs == [
        {
            "event": "feishu_inbound_dropped",
            "log_level": "info",
            "reason": reason,
            "message_type": "text",
            "message_id": "om1",
        }
    ]


@pytest.mark.parametrize(
    "raw",
    [
        {"header": ["im.message.receive_v1"], "event": {}},
        {"header": {**RAW["header"]}, "event": "malformed"},
        {"header": {**RAW["header"]}, "event": {"sender": {"sender_type": "user"}, "message": "m"}},
    ],
    ids=["header", "event", "message"],
)
def test_an_event_too_broken_to_describe_is_still_dropped(raw: dict[str, Any]) -> None:
    """连消息编号都取不出来：不记日志，也不能因为记日志而抛错。"""
    with capture_logs() as logs:
        assert normalize_event(raw, **KW) is None
    assert logs == []


def _of_size(size: int) -> dict[str, Any]:
    """整条事件正好 `size` 字节；内容是中文，按字节算不按字数算。"""
    empty = len(json.dumps(_private(content=json.dumps({"text": ""})), ensure_ascii=False).encode())
    wide, rest = divmod(size - empty, 3)
    text = "字" * wide + "x" * rest
    return _private(content=json.dumps({"text": text}, ensure_ascii=False))


def test_an_event_over_one_megabyte_is_dropped_and_logged() -> None:
    limit = 1024 * 1024
    with capture_logs() as logs:
        kept = normalize_event(_of_size(limit), **KW)
        assert kept is not None and kept.message_id == "om1"
        assert logs == []
        assert normalize_event(_of_size(limit + 1), **KW) is None
    assert [(e["event"], e["reason"], e["message_id"]) for e in logs] == [
        ("feishu_inbound_dropped", "too_large", "om1")
    ]


# ---------------------------------------------------------------- @ 占位符


@pytest.mark.parametrize(
    ("said", "kept"),
    [
        ("@_user_1 让 @_user_2 看一下", "让 @_user_2 看一下"),
        ("@_user_2 @_user_1 你们谁有空", "@_user_2 你们谁有空"),
        ("问 @_user_2 和 @_user_3 @_user_1", "问 @_user_2 和 @_user_3"),
        ("@_user_1 @_user_1 /new", "/new"),
    ],
    ids=["after", "before", "several", "bot_twice"],
)
def test_only_the_bots_own_mention_is_taken_out_of_the_text(said: str, kept: str) -> None:
    """@ 它自己的占位符去掉，命令才认得出来；@ 别人的留着，不然看不出这句话说到了谁。"""
    raw = copy.deepcopy(RAW)
    raw["event"]["message"].update(
        content=json.dumps({"text": said}),
        mentions=[
            # 它自己不排在第一个：不能按位置认。
            {"key": "@_user_2", "id": {"open_id": "ou_zhang"}, "name": "张三"},
            {"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "demo-bot"},
            {"key": "@_user_3", "id": {"open_id": "ou_li"}, "name": "李四"},
        ],
    )
    message = normalize_event(raw, **KW)
    assert message is not None and message.mentions_bot
    [part] = message.parts
    assert part.text.split() == kept.split()  # 去掉占位符后留几个空格不要紧
