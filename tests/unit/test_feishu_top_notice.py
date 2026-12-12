import uuid
from unittest.mock import AsyncMock

from coreman.core.db.models import OutboxItem
from coreman.core.platforms.feishu import FeishuError


class RecordingAPI:
    def __init__(self, fail: bool = False):
        self.calls = []
        self.fail = fail

    async def call(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if self.fail:
            raise FeishuError(232097, "no permission")
        return {}


def transport(api):
    from coreman.runtime.gateway_feishu.transport import FeishuTransport

    sender = FeishuTransport(None, api, bot_id=uuid.uuid4(), instance_id="t", generation=1)
    sender.fence = AsyncMock()
    return sender


async def test_marked_card_becomes_the_group_top_notice():
    api = RecordingAPI()
    item = OutboxItem(id=1, target={"chat_id": "oc_g"}, payload={"_top_notice": True})
    await transport(api).top_notice(item, "oc_g", "om_card")
    assert api.calls == [
        (
            "POST",
            "/open-apis/im/v1/chats/oc_g/top_notice/put_top_notice",
            {"json": {"chat_top_notice": [{"action_type": "1", "message_id": "om_card"}]}},
        )
    ]


async def test_unmarked_items_are_not_pinned_and_failures_do_not_resend():
    api = RecordingAPI(fail=True)
    sender = transport(api)
    await sender.top_notice(OutboxItem(id=1, target={}, payload={}), "oc_g", "om_x")
    assert api.calls == []
    # 置顶失败只记日志：消息已经发出去了，不能抛出去让这条重发。
    marked = OutboxItem(id=2, target={}, payload={"_top_notice": True})
    await sender.top_notice(marked, "oc_g", "om_x")
    assert len(api.calls) == 1
