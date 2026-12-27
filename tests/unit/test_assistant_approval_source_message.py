"""审批单里「针对哪条消息」这一段：按编号读那条消息时出错怎么办，放不下时原话怎么缩短。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from coreman.core.assistants.approvals import catalog, checks, content
from coreman.core.assistants.approvals.content import Facts
from coreman.core.feishu_personal.service import PersonalError

OWNER = "ou_zhang"
# 作用在一条已有消息上的工具：第一步就是按编号读那条消息。
ON_MESSAGE = [
    "feishu_edit_message",
    "feishu_recall_message",
    "feishu_add_reaction",
    "feishu_pin_message",
]


class FailingReader:
    """按编号读消息时报错，其余读接口照常返回；记下调过哪些接口。"""

    def __init__(self, error: str = "") -> None:
        self.error = error
        self.calls: list[str] = []

    async def __call__(self, key: str, **kw: Any) -> dict[str, Any]:
        self.calls.append(key)
        if key == "im.mget" and self.error:
            raise PersonalError(self.error)
        if key == "im.mget":
            return {
                "items": [
                    {
                        "message_id": "om_1",
                        "chat_id": "oc_1",
                        "msg_type": "text",
                        "sender": {"id": OWNER, "sender_type": "user"},
                        "body": {"content": json.dumps({"text": "在吗"})},
                    }
                ]
            }
        if key == "im.chat":
            return {"chat_mode": "p2p"}
        if key == "im.history":
            return {"items": []}
        return {}


async def check(reader: FailingReader, tool: str, chat_id: str | None = "oc_1") -> Facts:
    one = {"arguments": {"message_id": "om_1"}, "chat_id": chat_id}
    return await checks.check_call(reader, tool, one, owner_open_id=OWNER)


@pytest.mark.parametrize("tool", ON_MESSAGE)
async def test_acting_on_a_message_without_its_chat_is_refused_before_reading(tool: str) -> None:
    reader = FailingReader()
    with pytest.raises(checks.Rejected) as caught:
        await check(reader, tool, None)
    # 说的是「没带会话」，不是「消息没了」；会话也还没读。
    assert caught.value.code == "chat_id_required" and "chat_id" in caught.value.hint
    assert reader.calls == []
    # 带上会话就能通过：拒绝的只是缺会话这一点。
    assert (await check(reader, tool)).anchor_message_id == "om_1"


@pytest.mark.parametrize("code", ["authorization_required", "upstream_unavailable"])
@pytest.mark.parametrize("tool", ON_MESSAGE)
async def test_a_failure_to_read_is_not_reported_as_a_missing_message(tool: str, code: str) -> None:
    """授权失效（请所有者重新授权）、飞书暂时连不上都原样交出去，不能说成那条消息已经撤回。"""
    with pytest.raises(PersonalError) as caught:
        await check(FailingReader(code), tool)
    assert caught.value.code == code


@pytest.mark.parametrize("tool", ON_MESSAGE)
async def test_a_message_feishu_cannot_read_is_reported_as_gone(tool: str) -> None:
    with pytest.raises(checks.Rejected) as caught:
        await check(FailingReader("feishu_read_failed"), tool)
    assert caught.value.code == "message_gone"


@pytest.mark.parametrize("background", ["", "上周已经报过一次价。" * 40])
@pytest.mark.parametrize("length", [9600, 9750, 9850])
def test_a_quote_that_only_partly_fits_keeps_as_much_as_possible(
    length: int, background: str
) -> None:
    """正文很长、只剩一小段给原话：原话截到刚好占满上限，不多砍，正文一个字不少。"""
    said = Facts("p2p", "李四", "李四：" + "原" * 5000, "om_1", "李四", "原" * 5000)
    arguments = {"message_id": "om_1", "text": "正" * length, "format": "text", "uuid": "u1"}
    calls = [{"arguments": arguments, "chat_id": "oc_1", "anchor_message_id": "om_1"}]
    text = content.render_rich(
        catalog.entry("feishu_reply_message"), calls, [said], background=background
    )
    kept = text.count("原")
    assert text.count("正") == length
    assert content.QUOTE_MIN < kept < content.QUOTE_CAP - 1 and "原…" in text
    # 正好用满：再多留一个字就超过审批系统收得下的长度。
    assert len(text) == content.LIMIT
    # 原话都放不全时，助理自己的说明整段让位。
    assert "上周已经报过" not in text
