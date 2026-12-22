"""被 @ 时从飞书补拉群聊记录：刚进群、没开旁听时也看得到上面说了什么。"""

import json
from datetime import UTC, datetime, timedelta

import pytest

from coreman.core.chat import group_history
from coreman.core.crypto import Cipher
from coreman.core.platforms.feishu import FeishuClient, FeishuError
from tests.integration.test_group_observe import CHAT, observing_bot, say, with_feishu_app
from tests.integration.worker_helpers import MASTER, build_ctx, turn_block

ASKED = "你看一下上面的情况，怎么处理？"
NOW = datetime(2026, 3, 2, 6, 30, tzinfo=UTC)
LIST = "/open-apis/im/v1/messages"
MEMBERS = f"/open-apis/im/v1/chats/{CHAT}/members"


@pytest.fixture(autouse=True)
def _forget_denied():
    group_history._DENIED.clear()


def item(mid, text, minutes, *, sender=("user", "ou_a"), kind="text", **extra):
    at = NOW - timedelta(minutes=minutes)
    return {
        "message_id": mid,
        "chat_id": CHAT,
        "msg_type": kind,
        "create_time": str(int(at.timestamp() * 1000)),
        "sender": {"sender_type": sender[0], "id": sender[1]},
        "body": {"content": json.dumps({"text": text}, ensure_ascii=False)},
        **extra,
    }


def serve(monkeypatch, items, *, error=None, members_error=None):
    """接口从新到旧返回；记下每次请求的路径与参数。"""
    calls = []

    async def call(self, method, path, **kwargs):
        calls.append((path, kwargs.get("params") or {}))
        if path == MEMBERS:
            if members_error is not None:
                raise members_error
            return {"data": {"items": [{"member_id": "ou_a", "name": "李雷"}]}}
        if error is not None:
            raise error
        return {"data": {"items": items}}

    monkeypatch.setattr(FeishuClient, "call", call)
    return calls


async def fetch(bot, **kwargs):
    return await group_history.fetch(
        bot, CHAT, Cipher(MASTER), message_id="om_ask", before=NOW, **kwargs
    )


async def test_history_is_ordered_named_and_leaves_out_noise(db_session, monkeypatch):
    bot = await with_feishu_app(db_session, await observing_bot(db_session, "off"))
    calls = serve(
        monkeypatch,
        [
            item("om_later", "之后说的", -1),
            item("om_ask", ASKED, 0),
            item("om_gone", "撤回的", 1, deleted=True),
            item("om_sys", "进群提示", 2, kind="system", sender=("", "")),
            item("om_else", "别的群", 3, chat_id="oc_other"),
            item("om_self", "我来查", 4, sender=("app", "cli_observe")),
            item("om_peer", "巡检告警", 5, sender=("app", "cli_peer")),
            item("om_b", "我也遇到了", 6, sender=("user", "ou_b")),
            item("om_a", "支付回调超时", 60 * 24 * 2),
            item("om_old", "太早了", 60 * 24 * 8),
        ],
    )
    lines = await fetch(bot)
    assert [(line.sender, line.sender_kind, line.text) for line in lines] == [
        ("李雷", "human", "支付回调超时"),
        ("同事 1", "human", "我也遇到了"),
        ("机器人 1", "bot", "巡检告警"),
        (bot.name, "self", "我来查"),
    ]
    params = dict(calls)[LIST]
    assert (params["container_id_type"], params["container_id"]) == ("chat", CHAT)
    assert params["sort_type"] == "ByCreateTimeDesc"


async def test_history_keeps_only_the_latest_messages(db_session, monkeypatch):
    bot = await with_feishu_app(db_session, await observing_bot(db_session, "off"))
    serve(monkeypatch, [item(f"om{n}", f"第 {n} 条", n) for n in range(1, 51)])
    lines = await fetch(bot)
    assert len(lines) == group_history.HISTORY_LIMIT
    assert lines[-1].text == "第 1 条"


async def test_a_topic_reads_its_own_messages(db_session, monkeypatch):
    bot = await with_feishu_app(db_session, await observing_bot(db_session, "off"))
    calls = serve(monkeypatch, [item("om_a", "话题里的", 1)])
    assert [line.text for line in await fetch(bot, thread_id="omt_1")] == ["话题里的"]
    params = dict(calls)[LIST]
    assert (params["container_id_type"], params["container_id"]) == ("thread", "omt_1")
    # 话题不支持按时间取，带上会报错。
    assert "start_time" not in params and "end_time" not in params


async def test_without_the_permission_it_stops_trying_for_a_while(db_session, monkeypatch):
    bot = await with_feishu_app(db_session, await observing_bot(db_session, "off"))
    calls = serve(monkeypatch, [], error=FeishuError(230027, "denied"))
    assert await fetch(bot) is None
    tried = len(calls)
    assert await fetch(bot) is None and len(calls) == tried


async def test_other_failures_are_retried_next_time(db_session, monkeypatch):
    bot = await with_feishu_app(db_session, await observing_bot(db_session, "off"))
    serve(monkeypatch, [], error=FeishuError(230002, "not in chat"))
    assert await fetch(bot) is None
    serve(monkeypatch, [item("om_a", "支付", 1)], members_error=FeishuError(1, "x"))
    assert [line.sender for line in await fetch(bot)] == ["同事 1"]


async def run_mention(db_engine, db_session, bot):
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified

    from coreman.core.bus import instances, tasks
    from coreman.core.db.models import InboundEvent
    from coreman.runtime.worker.chat_handler import ChatTaskHandler
    from tests.fakes import fake_relay

    await say(db_session, bot, "om_ask", ASKED, mentions_bot=True)
    row = await db_session.scalar(
        select(InboundEvent).where(InboundEvent.platform_msg_id == "om_ask")
    )
    row.payload["raw"]["event"]["message"]["create_time"] = str(int(NOW.timestamp() * 1000))
    flag_modified(row, "payload")
    await instances.register(
        db_session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    await db_session.commit()
    turn = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    relay = fake_relay.FakeRelay("normal")
    ctx = build_ctx(db_engine, turn, relay_client_factory=lambda _r: relay.client())
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    return turn_block(relay.requests[0])


@pytest.mark.parametrize("mode", ["off", "on"])
async def test_a_bot_just_added_to_the_group_sees_what_was_said_above(
    db_engine, db_session, monkeypatch, mode
):
    bot = await with_feishu_app(db_session, await observing_bot(db_session, mode))
    serve(monkeypatch, [item("om_ask", ASKED, 0), item("om_a", "支付回调超时", 60)])
    block = await run_mention(db_engine, db_session, bot)
    assert "李雷: 支付回调超时" in block and "你看下" in block
    assert ASKED not in block


async def test_enough_stored_messages_need_no_request(db_engine, db_session, monkeypatch):
    bot = await with_feishu_app(db_session, await observing_bot(db_session))
    for n in range(group_history.ENOUGH_LINES):
        await say(db_session, bot, f"om{n}", f"第 {n} 句")
    calls = serve(monkeypatch, [item("om_a", "支付回调超时", 60)])
    block = await run_mention(db_engine, db_session, bot)
    assert "第 0 句" in block and "支付回调超时" not in block
    assert LIST not in dict(calls)


@pytest.mark.parametrize("failure", ["denied", "empty"])
async def test_nothing_to_add_leaves_the_stored_transcript(
    db_engine, db_session, monkeypatch, failure
):
    bot = await with_feishu_app(db_session, await observing_bot(db_session))
    await say(db_session, bot, "om1", "上周退货率多少？")
    serve(monkeypatch, [], error=FeishuError(230027, "denied") if failure == "denied" else None)
    assert "上周退货率多少？" in await run_mention(db_engine, db_session, bot)
