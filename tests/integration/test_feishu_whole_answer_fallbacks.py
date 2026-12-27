"""飞书不收卡片、单条发送出意外时：长回答换一种发法仍要完整送到，每一段恰好一次、顺序不变。"""

from __future__ import annotations

import json
import re

import pytest
from sqlalchemy import select

from coreman.core.bus import outbox
from coreman.core.db.models import FeishuDelivery, OutboxItem, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuError
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from tests.integration.test_feishu_transport import (
    RICH_ANSWER,
    FakeAPI,
    card_puts,
    finish,
    seed,
    tags_of,
)

pytestmark = pytest.mark.usefixtures("runtime_settings")

MESSAGES = "/open-apis/im/v1/messages"
SECTIONS = 12
LONG = "\n\n".join(f"〔{i}〕" + "很长的说明。" * 800 for i in range(SECTIONS))
IN_ORDER = [str(i) for i in range(SECTIONS)]


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch):
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


def _transport(factory, api, bot, generation) -> FeishuTransport:
    return FeishuTransport(factory, api, bot_id=bot.id, instance_id="old", generation=generation)


def _markers(contents) -> list[str]:
    """按送达顺序列出每一段的编号：少一段、多一遍、换了次序都看得出来。"""
    shown = "".join(json.dumps(content, ensure_ascii=False) for content in contents)
    return re.findall(r"〔(\d+)〕", shown)


class Refuses(FakeAPI):
    """`refused(方法, 路径, 请求体)` 认的请求拒收；收下的消息按先后记进 `delivered`。"""

    def __init__(self, refused, error):
        super().__init__()
        self.refused, self.error, self.delivered = refused, error, []

    async def call(self, method, path, **kwargs):
        body = kwargs.get("json") or {}
        if self.refused(method, path, body):
            raise self.error
        result = await super().call(method, path, **kwargs)
        if path == MESSAGES:
            self.delivered.append((body["msg_type"], json.loads(body["content"])))
        return result


async def _drained(factory, transport, task_id) -> None:
    """发到出站箱空为止；这条回复收了尾，没有发失败的。"""
    for _ in range(10):
        if not await transport.round():
            break
    async with factory() as session:
        assert (await session.get(TaskStream, task_id)).finish_pushed_at is not None
        items = list(await session.scalars(select(OutboxItem)))
        assert items and {item.status for item in items} == {"sent"}


@pytest.mark.parametrize("more_refused", [False, True], ids=["cards", "posts"])
async def test_refused_rich_card_is_replaced_together_with_its_continuations(
    db_session, db_engine, more_refused
):
    """主卡换成文字卡后，两种卡分页的位置不同：续卡也要跟着换，否则接不上。

    续卡再被拒收就改发普通消息，正文同样要接得上。
    """
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    def refused(method, path, body):
        if method == "PUT" and path.endswith("/cards/card1"):
            return "chart" in tags_of(json.loads(body["card"]["data"]))
        # 流式卡片本身发的是卡片引用，不算续卡。
        is_card = path == MESSAGES and "schema" in json.loads(body["content"])
        return more_refused and is_card

    api = Refuses(refused, FeishuError(200220))
    transport = _transport(factory, api, bot, generation)
    await transport.round()
    await finish(factory, row, f"{RICH_ANSWER}\n\n{LONG}")
    await _drained(factory, transport, row.task_id)

    [main] = card_puts(api)
    kinds = {kind for kind, _ in api.delivered}
    assert kinds == ({"post"} if more_refused else {"interactive"})
    shown = [main, *(content for _, content in api.delivered)]
    assert _markers(shown) == IN_ORDER
    # 编号之间的正文也不能少：一段会被切开，按单字数才不受切在哪里影响。
    body = "".join(json.dumps(content, ensure_ascii=False) for content in shown)
    assert body.count("很") == LONG.count("很")


async def test_long_answer_sent_as_plain_messages_arrives_whole(db_session, db_engine):
    """卡片建不出来，改发普通消息：一条装不下就分几条，一段都不能少。"""
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    api = Refuses(lambda _method, path, _body: "/cardkit/" in path, FeishuError(-2))
    transport = _transport(factory, api, bot, generation)
    await transport.round()
    async with factory() as session:
        assert (await session.get(FeishuDelivery, row.task_id)).fallback
    await finish(factory, row, LONG)
    await _drained(factory, transport, row.task_id)

    # 飞书按幂等键归并：条数对得上，才是用户真的看到这么多条。
    assert len(api.messages) == len(api.delivered) > 1
    assert {kind for kind, _ in api.delivered} == {"post"}
    texts = [node["text"] for _, post in api.delivered for [node] in post["zh_cn"]["content"]]
    assert "".join("".join(texts).split()) == "".join(LONG.split())


@pytest.mark.parametrize(
    "error", [RuntimeError("synthetic"), TimeoutError(), ValueError("synthetic")], ids=repr
)
async def test_any_unexpected_error_on_one_message_leaves_the_rest_flowing(
    db_session, db_engine, error
):
    """程序出错不只一种：不管抛的是什么，都只记在这一条上，同一轮里后面的照发。"""
    bot, _row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    api = Refuses(lambda _m, path, body: path == MESSAGES and "bad" in body["content"], error)
    async with factory() as session:
        for text in ("bad", "healthy"):
            await outbox.add(
                session,
                bot_id=bot.id,
                platform="feishu",
                kind="send",
                dedupe_key=text,
                target={"chat_id": "oc1"},
                payload={"text": text},
            )
        await session.commit()
    assert await _transport(factory, api, bot, generation).round() is False
    async with factory() as session:
        items = {i.dedupe_key: i for i in await session.scalars(select(OutboxItem))}
    bad, healthy = items["bad"], items["healthy"]
    assert (bad.status, bad.attempts, bad.last_error) == ("pending", 1, type(error).__name__)
    assert healthy.status == "sent"
