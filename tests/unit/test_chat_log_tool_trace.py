import uuid
from types import SimpleNamespace
from typing import Any

from coreman.runtime.worker.chat.records import log_entry

TRACE = [{"tool": "Bash", "target": "npm test"}]


def _entry(kind: str, trace: list[dict[str, str]] | None) -> Any:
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
        task=SimpleNamespace(id=1, claimed_at=None),
        stream_id=None,
        private_turn=False,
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
