"""消息列表卡片、置顶、标题、预览这些锦上添花的接口被拒时，正文照常送达、出站不反复重试。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from coreman.core.bus import outbox, streams
from coreman.core.chat import background_runs, liveness
from coreman.core.db.models import BackgroundRun, FeishuDelivery, OutboxItem, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuError
from coreman.runtime.gateway_feishu.cards import BACKGROUND_PANEL_ID
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from tests.integration.test_feishu_transport import FakeAPI, seed

pytestmark = pytest.mark.usefixtures("runtime_settings")

NO_PERMISSION = 99991672
FEED = "/open-apis/im/v2/app_feed_card"
PIN = "/open-apis/im/v2/feed_cards/bot_time_sentive"


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch):
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


class Refusing(FakeAPI):
    """应用没开通某一项权限：认得出的那几次调用被拒，其余照常。"""

    def __init__(self, refuses):
        super().__init__()
        self.refuses = refuses
        self.refused = []

    async def call(self, method, path, **kwargs):
        body = kwargs.get("json") or {}
        if self.refuses(method, path, body):
            self.refused.append((method, path))
            raise FeishuError(NO_PERMISSION)
        if method == "PUT" and path == f"{FEED}/batch" and self.refuses("POST", FEED, body):
            # 新建被拒的前提：这张卡片还没建过，改写时飞书说不存在。
            return {"data": {"failed_cards": [{"reason": 2}]}}
        return await super().call(method, path, **kwargs)


def _transport(db_engine, api, bot, generation):
    return FeishuTransport(
        make_session_factory(db_engine),
        api,
        bot_id=bot.id,
        instance_id="old",
        generation=generation,
    )


async def _long_running(session, row, chat_type):
    await session.execute(
        update(TaskStream)
        .where(TaskStream.task_id == row.task_id)
        .values(
            running_since=datetime.now(UTC) - timedelta(minutes=4),
            reply_context={
                "chat_id": "oc_g1",
                "message_id": "om_in",
                "chat_type": chat_type,
                "requester_user_id": "u1",
            },
        )
    )
    await session.commit()


async def _statuses(session):
    rows = await session.execute(select(OutboxItem.dedupe_key, OutboxItem.status))
    return {key.split(":")[0]: status for key, status in rows}


def _fields(body):
    return body["feed_cards"][0].get("update_fields") if body.get("feed_cards") else None


REFUSALS = {
    "heading": lambda m, p, b: p.endswith("/elements/thinking_panel"),
    "list-preview": lambda m, p, b: p.endswith("/settings") and "⏳" in b["settings"],
    "plan-insert": lambda m, p, b: m == "POST" and p.endswith("/cards/card1/elements"),
    "plan-replace": lambda m, p, b: m == "PUT" and p.endswith("/elements/plan_box"),
    "feed-refresh": lambda m, p, b: m == "PUT" and p == f"{FEED}/batch" and len(_fields(b)) > 1,
    "feed-create": lambda m, p, b: m == "POST" and p == FEED,
    "feed-preview": lambda m, p, b: m == "PUT" and p == f"{FEED}/batch" and len(_fields(b)) == 1,
    "feed-delete": lambda m, p, b: m == "DELETE" and p == f"{FEED}/batch",
}


@pytest.mark.parametrize("refusal", REFUSALS)
async def test_long_group_reply_streams_and_finishes_without_the_extras(
    db_session, db_engine, refusal
):
    """群里跑满一分钟的一轮，从流式到收尾把这些接口都用一遍：哪个被拒都不耽误正文。"""
    bot, row, generation = await seed(db_session)
    await _long_running(db_session, row, "group")
    api = Refusing(REFUSALS[refusal])
    transport = _transport(db_engine, api, bot, generation)

    async def pushed(text):
        before = len(api.calls)
        await transport.round()
        assert any(text in str(body) for _, _, body in api.calls[before:])
        delivery = await db_session.get(FeishuDelivery, row.task_id, populate_existing=True)
        assert (delivery.failures, delivery.retry_at, delivery.fallback) == (0, None, False)

    steps = [("读取订单", "in_progress"), ("读取订单", "completed")]
    for number, (step, status) in enumerate(steps, 1):
        await streams.update(
            db_session,
            row.task_id,
            pending_text="已经写好的正文。" * number,
            activity={"at": liveness.iso(datetime.now(UTC)), "label": f"运行命令：第 {number} 步"},
            plan=[{"text": step, "status": status}],
        )
        await db_session.commit()
        await pushed("已经写好的正文。" * number)
    await streams.complete(db_session, row.task_id, final_text="订单共 3 笔。")
    await db_session.commit()
    await pushed("订单共 3 笔。")
    stream = await db_session.get(TaskStream, row.task_id, populate_existing=True)
    assert stream.finish_pushed_at is not None
    # 收尾后稍等一会儿才删「进行中」卡片：这里直接拨到点。
    await db_session.execute(update(OutboxItem).values(not_before=datetime.now(UTC)))
    await db_session.commit()
    await transport.round()
    statuses = await _statuses(db_session)
    assert set(statuses.values()) <= {"sent"}
    # 清单没插进去，下次还要整块再插；列表预览两次内容不同，各试一次。
    assert len(api.refused) == (2 if refusal in {"plan-insert", "list-preview"} else 1)
    # 没建成的「进行中」卡片，收尾时不去删。
    assert ("feed_end" in statuses) == (refusal not in {"feed-create", "feed-refresh"})


async def test_private_reply_finishes_when_the_chat_cannot_be_pinned(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    await _long_running(db_session, row, "single")
    api = Refusing(lambda m, p, b: p == PIN)
    transport = _transport(db_engine, api, bot, generation)
    await streams.complete(db_session, row.task_id, final_text="订单共 3 笔。")
    # 之前那一轮置顶过，到点取消：取消不了也不反复重试。
    await outbox.add(
        db_session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key="unpin:earlier",
        target={"user_id": "u1"},
        payload={"_unpin": "u1"},
    )
    await db_session.commit()
    await transport.round()
    assert any("订单共 3 笔。" in str(body) for _, _, body in api.calls)
    delivery = await db_session.get(FeishuDelivery, row.task_id, populate_existing=True)
    assert (delivery.failures, delivery.fallback) == (0, False)
    stream = await db_session.get(TaskStream, row.task_id, populate_existing=True)
    assert stream.finish_pushed_at is not None
    # 没置顶成就不排取消置顶。
    assert list(await db_session.scalars(select(OutboxItem.dedupe_key))) == ["unpin:earlier"]
    assert await _statuses(db_session) == {"unpin": "sent"}
    assert len(api.refused) == 2


@pytest.mark.parametrize(
    ("refused", "preview"),
    [("/messages/om_reply", "耗时 133 秒 · 对接群"), ("/chats/", "耗时 133 秒")],
    ids=["position", "chat-name"],
)
async def test_done_card_is_shown_without_the_details_it_cannot_read(
    db_session, db_engine, refused, preview
):
    """读不到回复的位置或群名：「已完成」卡片照样改，少那一点信息而已。"""
    bot, row, generation = await seed(db_session)
    await db_session.execute(
        update(TaskStream).values(is_complete=True, finish_pushed_at=datetime.now(UTC))
    )
    db_session.add(FeishuDelivery(task_id=row.task_id, bot_id=bot.id, message_id="om_reply"))
    done = {"user": "u1", "task_id": row.task_id, "seconds": 133, "group": True, "question": ""}
    await outbox.add(
        db_session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key="done:1",
        target={"chat_id": "oc_g1"},
        payload={"markdown": "✅ 回复已生成", "_long_done": done},
    )
    await db_session.commit()

    class Details(Refusing):
        async def call(self, method, path, **kwargs):
            body = await super().call(method, path, **kwargs)
            if path.endswith("/messages/om_reply"):
                return {"data": {"items": [{"message_position": "272"}]}}
            return {"data": {"name": "对接群"}} if "/chats/" in path else body

    api = Details(lambda m, p, b: m == "GET" and refused in p)
    await _transport(db_engine, api, bot, generation).round()
    assert len(api.refused) == 1
    [put] = [body for m, p, body in api.calls if p == f"{FEED}/batch"]
    card = put["feed_cards"][0]["app_feed_card"]
    assert card["preview"] == preview and card["status_label"]["text"] == "已完成"
    # 位置读不到就只打开会话，不能带一个假位置把人带到别处。
    assert ("pos=" in card["link"]["link"]) == (refused == "/chats/")
    # 不往会话里再发一条。
    assert not [p for _, p, _ in api.calls if p == "/open-apis/im/v1/messages"]
    assert (await _statuses(db_session))["done"] == "sent"


async def test_background_block_is_refreshed_once_when_the_heading_is_refused(
    db_session, db_engine
):
    bot, row, generation = await seed(db_session)
    await db_session.execute(
        update(TaskStream).values(is_complete=True, finish_pushed_at=datetime.now(UTC))
    )
    db_session.add(
        FeishuDelivery(
            task_id=row.task_id, bot_id=bot.id, message_id="om_1", card_id="card1", is_static=True
        )
    )
    run = BackgroundRun(
        bot_id=bot.id,
        session_key="oc1",
        relay_session_id=uuid.uuid4(),
        origin_task_id=row.task_id,
        owner_platform_user_id="u1",
        platform="feishu",
        chat_id="oc1",
        chat_type="group",
        tasks=[{"id": "a", "description": "订单导出", "kind": "agent", "status": "completed"}],
        deadline=datetime.now(UTC) + timedelta(hours=1),
        card_ref={"task_id": row.task_id},
        state="finished",
    )
    db_session.add(run)
    await db_session.flush()
    await background_runs.queue_card(db_session, run, "t1")
    await db_session.commit()
    api = Refusing(REFUSALS["heading"])
    await _transport(db_engine, api, bot, generation).round()
    [element] = [
        json.loads(body["element"])
        for method, path, body in api.calls
        if method == "PUT" and path.endswith(f"/elements/{BACKGROUND_PANEL_ID}")
    ]
    assert "全部完成" in element["header"]["title"]["content"]
    assert api.refused
    assert list(await db_session.scalars(select(OutboxItem.status))) == ["sent"]


async def test_waiting_card_is_shown_when_the_message_position_is_unreadable(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    waiting = {"user": "u1", "message_id": "om_progress", "question": "先发哪批？", "code": "T-1"}
    await outbox.add(
        db_session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key="pending:1",
        target={"chat_id": "oc_g1"},
        payload={"_pending_feed": waiting},
    )
    await db_session.commit()
    api = Refusing(lambda m, p, b: m == "GET" and p.endswith("/messages/om_progress"))
    await _transport(db_engine, api, bot, generation).round()
    assert len(api.refused) == 1
    [put] = [body for _, p, body in api.calls if p == f"{FEED}/batch"]
    card = put["feed_cards"][0]["app_feed_card"]
    assert card["preview"] == "先发哪批？（T-1）" and "pos=" not in card["link"]["link"]
    assert (await _statuses(db_session))["pending"] == "sent"
