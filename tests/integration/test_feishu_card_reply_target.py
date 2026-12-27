"""同时答几个会话时，每张回答卡片都回到自己那条提问下面，不串到别的消息、别的群。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import streams, tasks
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from tests.integration.test_feishu_transport import FakeAPI, seed

pytestmark = pytest.mark.usefixtures("runtime_settings")

MESSAGES = "/open-apis/im/v1/messages"
CARDS = "/open-apis/cardkit/v1/cards"


class Feishu(FakeAPI):
    """每张卡片各有编号；记下卡片发到了哪里、最后写进去的是什么。"""

    def __init__(self) -> None:
        super().__init__()
        self.cards = 0
        self.posted: dict[str, list[tuple[str, str]]] = {}
        self.content: dict[str, str] = {}

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = kwargs.get("json") or {}
        # 飞书按 uuid 去重：同一个 uuid 再发，返回的是先前那条，新的不会出现。
        repeated = body.get("uuid") in self.messages
        result = await super().call(method, path, **kwargs)
        if path == CARDS:
            self.cards += 1
            return {"data": {"card_id": f"card{self.cards}"}}
        if method == "PUT" and path.startswith(f"{CARDS}/") and path.count("/") == 5:
            self.content[path.rsplit("/", 1)[1]] = json.dumps(body, ensure_ascii=False)
        if body.get("msg_type") == "interactive" and not repeated:
            card = json.loads(body["content"])["data"]["card_id"]
            if path.endswith("/reply"):
                target = ("reply", path.removeprefix(f"{MESSAGES}/").removesuffix("/reply"))
            else:
                target = (kwargs["params"]["receive_id_type"], body["receive_id"])
            self.posted.setdefault(card, []).append(target)
        return result


async def test_each_answer_card_goes_to_the_message_that_asked(
    db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)
    bot, first, generation = await seed(db_session)
    await streams.complete(db_session, first.task_id, final_text="答案甲")
    for answer, context in (
        ("答案乙", {"chat_id": "oc_other", "message_id": "om_other"}),
        # 没有提问消息的（不是由某条消息引起的回答）：直接发进它自己的会话。
        ("答案丙", {"chat_id": "oc_plain"}),
    ):
        task = await tasks.enqueue(
            db_session, tasks.NewTask(bot_id=bot.id, kind="chat", payload={}, dedupe_key=answer)
        )
        assert task is not None
        await streams.create(
            db_session,
            task_id=task.id,
            bot_id=bot.id,
            platform="feishu",
            stream_id=answer,
            reply_context=context,
            lease_generation=generation,
            running_since=datetime.now(UTC),
        )
        await streams.complete(db_session, task.id, final_text=answer)
    await db_session.commit()

    api = Feishu()
    transport = FeishuTransport(
        make_session_factory(db_engine),
        api,  # type: ignore[arg-type]
        bot_id=bot.id,
        instance_id="old",
        generation=generation,
    )
    await transport.round()

    where = {
        answer: api.posted.get(card)
        for card, content in api.content.items()
        for answer in ("答案甲", "答案乙", "答案丙")
        if answer in content
    }
    assert where == {
        "答案甲": [("reply", "om_in")],
        "答案乙": [("reply", "om_other")],
        "答案丙": [("chat_id", "oc_plain")],
    }
    assert len(api.posted) == 3
