"""引用的合并转发里还套着合并转发、只有文字、有别的机器人发言：读出的文字与说话人。"""

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import InboundEvent
from coreman.core.i18n.messages import msg
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, run
from tests.integration.test_feishu_quote import (
    _api_message,
    _feishu_bot,
    _serve,
    _serve_resources,
    _set_parent,
)
from tests.integration.worker_helpers import user_input


def _forward(message_id: str, upper: str | None = None, sender: str = "ou_a") -> dict[str, Any]:
    extra = {"upper_message_id": upper} if upper else {}
    content = {"content": "Merged and Forwarded Message"}
    return _api_message(message_id, "merge_forward", content, sender_id=sender, **extra)


def _said(message_id: str, upper: str, text: str, **who: Any) -> dict[str, Any]:
    return _api_message(message_id, "text", {"text": text}, upper_message_id=upper, **who)


async def _quote(
    engine: AsyncEngine,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *items: dict[str, Any],
    parts: list[dict[str, Any]] | None = None,
) -> tuple[Any, list[tuple[str, str, str]]]:
    """引用这条合并转发问一句（消息编号 om_ask，`parts` 是它自己的内容）；返回模型收到的用户
    消息，以及去飞书下载过的附件。"""
    bot = await _feishu_bot(session)
    task = await chat_task(session, bot, "总结一下", chat_id="oc_same", parts=parts)
    event = await session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    event.platform_msg_id = "om_ask"
    await _set_parent(session, task, "om_fw", "oc_same")
    _serve(monkeypatch, *items)
    fetched = _serve_resources(monkeypatch)
    relay = FakeRelay("normal")
    await run(engine, task, relay)
    return user_input(relay.requests[0]), fetched


async def test_a_text_only_forward_names_every_speaker(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    content, fetched = await _quote(
        db_engine,
        db_session,
        monkeypatch,
        _forward("om_fw"),
        _said("om_1", "om_fw", "昨天的构建过了吗", sender_id="ou_a"),
        _said("om_2", "om_fw", "构建通过", sender_type="app", sender_id="cli_other"),
        _said("om_3", "om_fw", "收到", sender_id="ou_b"),
    )
    # 别的应用发的写「机器人」，不占「用户 N」的编号。
    quoted = "\n".join(
        [
            "[合并转发的聊天记录]",
            "用户 1: 昨天的构建过了吗",
            "机器人: 构建通过",
            "用户 2: 收到",
        ]
    )
    assert content == msg("quote_text_prefix", quoted=quoted, text="总结一下")
    assert fetched == []


async def test_an_image_sent_along_with_a_quoted_text_only_forward_is_kept(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只有文字的转发按文字引用：提问时自己带的图片照样交给模型。"""
    own = {"message_id": "om_ask", "file_key": "img_own", "type": "image"}
    content, fetched = await _quote(
        db_engine,
        db_session,
        monkeypatch,
        _forward("om_fw"),
        _said("om_1", "om_fw", "改成这种样式"),
        parts=[{"type": "text", "text": "总结一下"}, {"type": "image", "ref": own}],
    )
    quoted = "[合并转发的聊天记录]\n用户 1: 改成这种样式"
    assert content[0]["text"] == msg("quote_text_prefix", quoted=quoted, text="总结一下")
    assert fetched == [("om_ask", "img_own", "image")]
    assert content[1]["image_url"]["url"].startswith("data:image/png;")


async def test_forwards_inside_a_forward_are_unfolded_with_indentation(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    content, fetched = await _quote(
        db_engine,
        db_session,
        monkeypatch,
        _forward("om_fw"),
        _said("om_1", "om_fw", "看看这段", sender_id="ou_a"),
        _forward("om_in", "om_fw", sender="ou_b"),
        _said("om_2", "om_in", "接口改好了", sender_id="ou_c"),
        _api_message(
            "om_3", "image", {"image_key": "img_in"}, sender_id="ou_c", upper_message_id="om_in"
        ),
        _said("om_4", "om_fw", "就这些", sender_id="ou_a"),
    )
    quoted = "\n".join(
        [
            "[合并转发的聊天记录]",
            "用户 1: 看看这段",
            "用户 2: [合并转发的聊天记录]",
            "  用户 3: 接口改好了",
            "  用户 3: [图片]",
            "用户 1: 就这些",
        ]
    )
    assert content[0]["text"] == msg(
        "quote_text_prefix", quoted=f"{quoted} {msg('media_image_placeholder')}", text="总结一下"
    )
    # 内层的图片同样挂在最外层那条合并转发上下载。
    assert fetched == [("om_fw", "img_in", "image")]


async def test_very_deep_forwards_stop_at_the_third_level(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    content, _ = await _quote(
        db_engine,
        db_session,
        monkeypatch,
        _forward("om_fw"),
        _forward("om_l1", "om_fw"),
        _forward("om_l2", "om_l1"),
        _said("om_t2", "om_l2", "第三层的话"),
        _forward("om_l3", "om_l2"),
        _said("om_t3", "om_l3", "第四层的话"),
    )
    quoted = "\n".join(
        [
            "[合并转发的聊天记录]",
            "用户 1: [合并转发的聊天记录]",
            "  用户 1: [合并转发的聊天记录]",
            "    用户 2: 第三层的话",
            # 再往里只留一行标记，看得出还有一层没展开。
            "    用户 1: [合并转发的聊天记录]",
        ]
    )
    assert content == msg("quote_text_prefix", quoted=quoted, text="总结一下")
