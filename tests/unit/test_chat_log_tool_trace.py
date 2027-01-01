import uuid
from types import SimpleNamespace
from typing import Any

from coreman.runtime.worker.chat.records import log_entry

TRACE = [{"tool": "Bash", "target": "npm test"}]


def _entry(kind: str, trace: list[dict[str, str]] | None, *, personal: bool = False) -> Any:
    bot = SimpleNamespace(
        id=uuid.uuid4(), bot_key="demo-bot", platform="feishu", model="m", kind=kind
    )
    speaker = SimpleNamespace(
        user_id=None, platform_user_id="u1", login_name=None, display_name=None
    )
    intake: Any = SimpleNamespace(
        bot=bot,
        speaker=speaker,
        chat_type="single",
        message_type="text",
        chat_id="c1",
        session_key="c1",
        relay_id=None,
        inbound=SimpleNamespace(id=1, payload={}, platform_msg_id="m1"),
        text="跑一下测试",
    )
    ctx: Any = SimpleNamespace(
        task=SimpleNamespace(id=1, claimed_at=None, payload={}),
        stream_id=None,
        private_turn=False,
        personal_tools_turn=personal,
        redact=lambda text: text,
    )
    return log_entry(ctx, intake, status="success", tool_trace=trace)


def test_ordinary_bots_keep_the_trace_and_an_empty_one_is_stored_as_null() -> None:
    assert _entry("standard", TRACE).tool_trace == TRACE
    assert _entry("standard", []).tool_trace is None
    assert _entry("standard", None).tool_trace is None


def test_personal_assistants_never_record_a_trace() -> None:
    """助理的对话内容是封存的，这一列不在封存范围里：不能把它做过什么明文留在库里。"""
    assert _entry("assistant", TRACE).tool_trace is None


def test_a_turn_with_the_owners_personal_tools_mounted_is_marked_even_without_a_call() -> None:
    """挂了本人飞书 / 企微个人工具的一轮，不管调没调、工具名认不认得出，都在轨迹里记一个记号：
    接续摘要按它把整个会话挡掉。"""
    from coreman.core.chat.tool_trace import PERSONAL_MARK

    mark = {"tool": PERSONAL_MARK}
    assert _entry("standard", None, personal=True).tool_trace == [mark]
    assert _entry("standard", [], personal=True).tool_trace == [mark]
    assert _entry("standard", TRACE, personal=True).tool_trace == [mark, *TRACE]
    # 没挂的一轮照旧。
    assert _entry("standard", TRACE).tool_trace == TRACE
    # 个人助理整个不记轨迹（也就不记这个记号；助理从来不写摘要）。
    assert _entry("assistant", TRACE, personal=True).tool_trace is None
