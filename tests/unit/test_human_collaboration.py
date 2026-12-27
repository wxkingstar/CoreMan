import copy
import json
import uuid
from unittest.mock import AsyncMock

import pytest

from coreman.core.chat import human_collaboration as human
from coreman.core.db.models import OutboxItem


class RecordingAPI:
    def __init__(self):
        self.calls = []

    async def call(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        return {"data": {"message_id": "om_ask"}}


def transport(api):
    from coreman.runtime.gateway_feishu.transport import FeishuTransport

    sender = FeishuTransport(None, api, bot_id=uuid.uuid4(), instance_id="t", generation=1)
    sender.fence = AsyncMock()
    return sender


async def test_direct_ask_is_sent_to_the_colleague_by_user_id():
    api = RecordingAPI()
    item = OutboxItem(
        id=1,
        target={"user_id": "expert-id"},
        payload={"_human_collaboration_id": "x", "_human_phase": "ask", "markdown": "口径？"},
    )
    await transport(api)._send_item(item)
    _, path, kwargs = api.calls[-1]
    assert path == "/open-apis/im/v1/messages"
    assert kwargs["params"] == {"receive_id_type": "user_id"}
    assert kwargs["json"]["receive_id"] == "expert-id"
    content = json.loads(kwargs["json"]["content"])["zh_cn"]["content"]
    assert content == [[{"tag": "md", "text": "口径？"}]]
    assert item.payload["_feishu_message_id"] == "om_ask"


async def test_group_ask_replies_to_origin_with_platform_at_node():
    api = RecordingAPI()
    item = OutboxItem(
        id=2,
        target={"chat_id": "group", "message_id": "origin"},
        payload={
            "_human_collaboration_id": "x",
            "_human_phase": "ask",
            "_mention_user_id": "expert-id",
            "markdown": "口径？",
        },
    )
    await transport(api)._send_item(item)
    _, path, kwargs = api.calls[-1]
    assert path.endswith("/origin/reply")
    content = json.loads(kwargs["json"]["content"])["zh_cn"]["content"]
    assert content[0] == [{"tag": "at", "user_id": "expert-id"}]


async def test_mention_post_degrades_card_blocks():
    # 后台任务回合走 @ 提问人的 post：```card:followups``` 不能原样露出 JSON。
    api = RecordingAPI()
    body = (
        "**后台任务 ② 完成**\n\n4. **正式环境还没发**：#390 到 #393 都还没发。\n\n"
        '```card:followups\n{"questions": ["发正式环境"]}\n```\n\n'
        '```card:callout\n{"level": "info", "title": "提示", "text": "已发测试环境"}\n```'
    )
    item = OutboxItem(
        id=3,
        target={"chat_id": "group", "message_id": "origin"},
        payload={"markdown": body, "_mention_user_id": "owner-id"},
    )
    await transport(api)._send_item(item)
    content = json.loads(api.calls[-1][2]["json"]["content"])["zh_cn"]["content"]
    text = content[1][0]["text"]
    assert content[0] == [{"tag": "at", "user_id": "owner-id"}]
    assert "card:" not in text and "questions" not in text
    assert "#390 到 #393 都还没发" in text and "已发测试环境" in text


async def test_mention_post_keeps_plain_markdown_untouched():
    api = RecordingAPI()
    body = "**完成**\n\n```python\nprint(1)\n```"
    item = OutboxItem(
        id=4,
        target={"chat_id": "group", "message_id": "origin"},
        payload={"markdown": body, "_mention_user_id": "owner-id"},
    )
    await transport(api)._send_item(item)
    content = json.loads(api.calls[-1][2]["json"]["content"])["zh_cn"]["content"]
    assert content[1] == [{"tag": "md", "text": body}]


def test_reply_threading_keeps_root_id():
    from coreman.runtime.gateway_feishu.inbound import normalize_event
    from tests.unit.test_feishu_inbound import KW, RAW

    raw = copy.deepcopy(RAW)
    raw["event"]["message"]["parent_id"] = "om_parent"
    raw["event"]["message"]["root_id"] = "om_root"
    normalized = normalize_event(raw, **KW)
    assert normalized is not None
    assert normalized.reply_context["parent_id"] == "om_parent"
    assert normalized.reply_context["root_id"] == "om_root"


@pytest.mark.parametrize(
    ("key", "valid"),
    [("human:" + str(uuid.UUID(int=1)), True), ("human:nope", False), ("bot_key", False)],
)
def test_partner_keys_are_namespaced(key, valid):
    assert (human.parse_key(key) is not None) is valid


def test_model_markup_cannot_mention_anyone():
    assert "<at" not in human.sanitize('<at user_id="all"></at>问题')
    assert "问题" in human.sanitize('<at user_id="all"></at>问题')


async def test_mention_post_does_not_ping_everyone():
    """正文是模型写的：@ 所有人只留文字，平台加的那个 @ 照常提醒本人。"""
    api = RecordingAPI()
    item = OutboxItem(
        id=5,
        target={"chat_id": "group", "message_id": "origin"},
        payload={"markdown": '做完了 <at user_id="all"></at>', "_mention_user_id": "owner-id"},
    )
    await transport(api)._send_item(item)
    content = json.loads(api.calls[-1][2]["json"]["content"])["zh_cn"]["content"]
    assert content[0] == [{"tag": "at", "user_id": "owner-id"}]
    assert "做完了" in content[1][0]["text"] and "<at" not in content[1][0]["text"]
