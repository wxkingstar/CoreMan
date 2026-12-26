import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from coreman.core import feishu_open
from coreman.core.bus import instances, leases, outbox, streams, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import liveness
from coreman.core.db.models import (
    Bot,
    FeishuDelivery,
    FeishuSentMessage,
    InboundEvent,
    OutboxItem,
    TaskStream,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuClient, FeishuError
from coreman.runtime.gateway_feishu.transport import FeishuTransport, LeaseLost, api_id

# 消息流卡片的跳转链接用平台公网地址（get_settings）。
pytestmark = pytest.mark.usefixtures("runtime_settings")


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch):
    """频控间隔只为保护真实的飞书接口；FakeAPI 不限频，每次调用都等 0.3 秒只会拖慢用例。"""
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.messages = {}
        self.failure = None

    async def call(self, method, path, **kwargs):
        body = kwargs.get("json") or {}
        self.calls.append((method, path, body))
        if self.failure:
            raise FeishuError(self.failure)
        if path == "/open-apis/cardkit/v1/cards":
            return {"data": {"card_id": "card1"}}
        if path.endswith("/reply") or path == "/open-apis/im/v1/messages":
            mid = self.messages.setdefault(body["uuid"], f"om_{len(self.messages) + 1}")
            return {"data": {"message_id": mid}}
        return {"data": {}}


async def seed(session):
    user = User(display_name="test")
    session.add(user)
    await session.flush()
    bot = Bot(
        bot_key="feishu",
        platform="feishu",
        name="test",
        created_by=user.id,
        model="vllm/test",
        working_dir="/d",
        credentials_enc="unused",
    )
    session.add(bot)
    await session.flush()
    for name in ("old", "new"):
        await instances.register(
            session, instance_id=name, service="gateway-feishu", version="test", capacity=None
        )
    await leases.ensure_rows(session, "feishu")
    lease = await leases.acquire(session, bot_id=bot.id, platform="feishu", instance_id="old")
    task = await tasks.enqueue(session, NewTask(bot_id=bot.id, kind="chat", payload={}))
    row = await streams.create(
        session,
        task_id=task.id,
        bot_id=bot.id,
        platform="feishu",
        stream_id="s",
        reply_context={"chat_id": "oc1", "message_id": "om_in"},
        lease_generation=lease.generation,
        running_since=datetime.now(UTC),
    )
    await streams.update(session, task.id, pending_text="hello", thinking_md="think")
    await session.commit()
    await session.refresh(row)
    return bot, row, lease.generation


async def test_card_identity_and_sequence_survive_takeover(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    old = FeishuTransport(factory, api, bot_id=bot.id, instance_id="old", generation=generation)
    await old.round()
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.message_id == "om_1"
        first_sequence = delivery.sequence
        await leases.release(session, bot_id=bot.id, instance_id="old", generation=generation)
        lease = await leases.acquire(session, bot_id=bot.id, platform="feishu", instance_id="new")
        await streams.complete(session, row.task_id, final_text="completed")
        await session.commit()
        next_generation = lease.generation
    with pytest.raises(LeaseLost):
        await old.round()
    new = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="new", generation=next_generation
    )
    await new.round()
    assert len([c for c in api.calls if c[1] == "/open-apis/cardkit/v1/cards"]) == 1
    assert len(api.messages) == 1
    sequences = [body["sequence"] for _, _, body in api.calls if "sequence" in body]
    assert sequences == sorted(set(sequences)) and sequences[-1] > first_sequence
    async with factory() as session:
        assert (await session.get(TaskStream, row.task_id)).finish_pushed_at is not None
        assert (await session.get(FeishuDelivery, row.task_id)).is_static


async def test_long_stream_renews_streaming_instead_of_going_static(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        delivery.created_at = datetime.now(UTC) - timedelta(minutes=10)
        await streams.update(session, row.task_id, pending_text="after ten minutes")
        await session.commit()
    await transport.round()
    renewals = [
        json.loads(body["settings"])
        for method, path, body in api.calls
        if path == "/open-apis/cardkit/v1/cards/card1/settings"
    ]
    assert renewals and renewals[-1]["config"]["streaming_mode"] is True
    async with factory() as session:
        assert not (await session.get(FeishuDelivery, row.task_id)).is_static
    # 续开之后仍是逐字的流式文本更新，而不是整卡替换。
    assert any(
        method == "PUT"
        and path.endswith("/elements/answer/content")
        and body["content"] == "after ten minutes"
        for method, path, body in api.calls
    )
    assert not any(
        method == "PUT" and path.endswith("/cards/card1") for method, path, _ in api.calls
    )
    async with factory() as session:
        await streams.complete(session, row.task_id, final_text="long task completed")
        await session.commit()
    await transport.round()
    assert any("long task completed" in str(body) for _, _, body in api.calls)
    assert len(api.messages) == 1
    async with factory() as session:
        assert (await session.get(TaskStream, row.task_id)).finish_pushed_at is not None
        assert not (await session.scalars(select(OutboxItem))).all()


async def test_round_checks_the_lease_fence_once(db_session, db_engine):
    """租约围栏每轮只在开头查一次：轮内每一次平台调用不再逐次回表。"""
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="notice",
            target={"chat_id": "oc1"},
            payload={"markdown": "notice"},
        )
        await session.commit()
    fences = 0
    real_fence = transport.fence

    async def counting_fence():
        nonlocal fences
        fences += 1
        await real_fence()

    transport.fence = counting_fence
    assert await transport.round() is False  # 出站发完了，不用接着来
    assert fences == 1 and len(api.calls) >= 4
    async with factory() as session:
        assert (await session.scalar(select(OutboxItem))).status == "sent"


async def test_output_lock_on_a_guard_connection_keeps_a_second_child_out(db_session, db_engine):
    """出站锁是常驻连接上的会话级锁：它不退出，同一 bot 的另一个 child 一张卡片都碰不了；
    连接本身不停在事务里，不会挡住迁移里的在线建索引。"""
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    first_api, second_api = FakeAPI(), FakeAPI()
    # 与子进程一致：守护连接来自 NullPool 的 AUTOCOMMIT 引擎，close 真正断开连接、释放会话级锁。
    guard_engine = create_async_engine(
        db_engine.url, poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    async with guard_engine.connect() as first_guard, guard_engine.connect() as second_guard:
        first = FeishuTransport(
            factory,
            first_api,
            bot_id=bot.id,
            instance_id="old",
            generation=generation,
            guard=first_guard,
        )
        second = FeishuTransport(
            factory,
            second_api,
            bot_id=bot.id,
            instance_id="old",
            generation=generation,
            guard=second_guard,
        )
        await first.round()
        assert first_api.calls
        pid = await first_guard.scalar(text("SELECT pg_backend_pid()"))
        async with factory() as session:
            in_transaction = await session.scalar(
                text("SELECT xact_start IS NOT NULL FROM pg_stat_activity WHERE pid = :pid"),
                {"pid": pid},
            )
        assert in_transaction is False
        assert await second.round() is False and second_api.calls == []
        await first_guard.close()  # 第一个 child 退出：连接关闭，会话级锁随之释放
        async with factory() as session:
            await streams.complete(session, row.task_id, final_text="done")
            await session.commit()
        await second.round()
        assert second_api.calls
    await guard_engine.dispose()


async def test_outbox_permanent_platform_rejection_is_visible(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="notify",
            target={"chat_id": "oc1"},
            payload={"markdown": "notice"},
        )
        await session.commit()
    api.failure = 230013
    await transport.consume_one()
    async with factory() as session:
        item = await session.scalar(select(OutboxItem))
        assert item.status == "failed" and "230013" in item.last_error


async def test_bad_card_does_not_block_notices_and_final_falls_back(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    original = api.call

    async def rejecting_card(method, path, **kwargs):
        if "/cardkit/" in path:
            raise FeishuError(230013)
        return await original(method, path, **kwargs)

    api.call = rejecting_card
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="unrelated",
            target={"chat_id": "oc1"},
            payload={"text": "unrelated"},
        )
        await streams.complete(session, row.task_id, final_text="<think>internal</think>visible")
        await session.commit()
    await transport.round()
    async with factory() as session:
        assert (await session.scalar(select(OutboxItem))).status == "sent"
        assert (await session.get(FeishuDelivery, row.task_id)).fallback
    await transport.round()
    async with factory() as session:
        final = await session.scalar(select(OutboxItem).where(OutboxItem.dedupe_key != "unrelated"))
        assert final.status == "sent"
        # 兜底入队的正文按 post 发，不再尝试卡片。
        assert final.payload == {
            "markdown": "visible",
            "_typing_task_id": row.task_id,
            "_plain": True,
        }
        assert (await session.get(TaskStream, row.task_id)).finish_pushed_at


async def test_typing_survives_thinking_and_failed_answer_then_cleans_after_delivery(
    db_session, db_engine
):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class ReactionAPI(FakeAPI):
        reject_answer = False

        async def call(self, method, path, **kwargs):
            if path.endswith("/reactions"):
                self.calls.append((method, path, kwargs.get("json")))
                return {"data": {"reaction_id": "reaction1"}}
            if self.reject_answer and path.endswith("/elements/answer/content"):
                raise FeishuError(999)
            return await super().call(method, path, **kwargs)

    api = ReactionAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text="", thinking_md="working")
        await session.commit()
    await transport.round()
    assert any(
        path.endswith("/reactions") and body["reaction_type"]["emoji_type"] == "Typing"
        for _, path, body in api.calls
    )
    assert not any(method == "DELETE" for method, _, _ in api.calls)
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text="actual answer")
        await session.commit()
    api.reject_answer = True
    await transport.round()
    assert not any(method == "DELETE" for method, _, _ in api.calls)
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        delivery.retry_at = None
        await session.commit()
    api.reject_answer = False
    # Restart must reuse the saved reaction and clean it only after the answer is delivered.
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    assert sum(path.endswith("/reactions") for _, path, _ in api.calls) == 1
    answer_index = max(
        i for i, (_, path, _) in enumerate(api.calls) if path.endswith("/elements/answer/content")
    )
    delete_index = next(i for i, (method, _, _) in enumerate(api.calls) if method == "DELETE")
    assert answer_index < delete_index
    await transport.round()
    assert sum(path.endswith("/reactions") for _, path, _ in api.calls) == 1


async def test_typing_cleanup_retries_after_stream_is_finished(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class CleanupAPI(FakeAPI):
        reject_delete = True

        async def call(self, method, path, **kwargs):
            if path.endswith("/reactions"):
                return {"data": {"reaction_id": "reaction1"}}
            if method == "DELETE" and self.reject_delete:
                raise FeishuError(999)
            return await super().call(method, path, **kwargs)

    api = CleanupAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    async with factory() as session:
        await streams.complete(session, row.task_id, final_text="done")
        await session.commit()
    await transport.round()
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.reaction_id == "reaction1" and delivery.reaction_done
        assert (await session.get(TaskStream, row.task_id)).finish_pushed_at
        delivery.reaction_retry_at = None
        await session.commit()
    api.reject_delete = False
    await transport.round()
    async with factory() as session:
        assert (await session.get(FeishuDelivery, row.task_id)).reaction_id is None


async def test_missing_reaction_permission_does_not_block_answer(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class NoPermissionAPI(FakeAPI):
        async def call(self, method, path, **kwargs):
            if path.endswith("/reactions"):
                raise FeishuError(99991672)
            return await super().call(method, path, **kwargs)

    api = NoPermissionAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.message_id and not delivery.fallback and delivery.failures == 0
        assert delivery.reaction_done
    assert any(body.get("content") == "hello" for _, _, body in api.calls)


@pytest.mark.usefixtures("assistant_master")
async def test_personal_assistant_gets_no_typing_reaction(db_session, db_engine):
    from tests.integration.assistant_helpers import into_assistant

    bot, row, generation = await seed(db_session)
    owner = User(display_name="所有者")
    db_session.add(owner)
    await db_session.flush()
    await into_assistant(db_session, bot, owner)
    factory = make_session_factory(db_engine)

    class ReactionAPI(FakeAPI):
        async def call(self, method, path, **kwargs):
            if path.endswith("/reactions"):
                self.calls.append((method, path, kwargs.get("json")))
                return {"data": {"reaction_id": "reaction1"}}
            return await super().call(method, path, **kwargs)

    api = ReactionAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        await streams.complete(session, row.task_id, final_text="done")
        await session.commit()
    await transport.round()
    # 个人助理收到消息不打「打字中」表情；回复照常发出。
    assert not any("/reactions" in path for _, path, _ in api.calls)
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.message_id and delivery.reaction_id is None


async def test_card_only_answer_waits_for_outbox_delivery(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class CardAPI(FakeAPI):
        fail_card = True

        async def call(self, method, path, **kwargs):
            if path.endswith("/reactions"):
                return {"data": {"reaction_id": "reaction1"}}
            if path == "/open-apis/im/v1/messages" and self.fail_card:
                raise FeishuError(999)
            return await super().call(method, path, **kwargs)

    api = CardAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text="")
        await streams.complete(
            session,
            row.task_id,
            final_text="",
            pending_card={
                "schema": "2.0",
                "body": {"elements": [{"tag": "markdown", "content": "请选择"}]},
            },
        )
        await session.commit()
    await transport.round()
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.reaction_id == "reaction1" and not delivery.reaction_done
        item = await session.scalar(select(OutboxItem))
        item.not_before = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    api.fail_card = False
    await transport.round()
    async with factory() as session:
        assert (await session.get(FeishuDelivery, row.task_id)).reaction_done


async def test_fallback_thinking_only_completion_cleans_typing(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    async with factory() as session:
        session.add(FeishuDelivery(task_id=row.task_id, fallback=True, reaction_id="reaction1"))
        await streams.complete(session, row.task_id, final_text="<think>only process</think>")
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.reaction_done and delivery.reaction_id is None
        assert not list(await session.scalars(select(OutboxItem)))


async def test_permanent_outbox_failure_ends_typing(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class PermanentAPI(FakeAPI):
        async def call(self, method, path, **kwargs):
            if path == "/open-apis/im/v1/messages":
                raise FeishuError(230013)
            return await super().call(method, path, **kwargs)

    async with factory() as session:
        session.add(FeishuDelivery(task_id=row.task_id, fallback=True, reaction_id="reaction1"))
        await streams.complete(session, row.task_id, final_text="answer")
        await session.commit()
    transport = FeishuTransport(
        factory, PermanentAPI(), bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        assert (await session.scalar(select(OutboxItem))).status == "failed"
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.reaction_done and delivery.reaction_id is None


def _headings(api):
    return [
        json.loads(body["partial_element"])["header"]["title"]["content"]
        for _, path, body in api.calls
        if path.endswith("/elements/thinking_panel")
    ]


async def test_status_line_changes_only_with_activity(db_session, db_engine):
    """状态行不做动画：没有新事件就不改卡；静默过阈值改一次 ⚠️，来了新动作再改回来。"""
    bot, row, generation = await seed(db_session)
    await streams.update(db_session, row.task_id, pending_text="", thinking_md="waiting")
    await db_session.commit()
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    created = [body for _, path, body in api.calls if path == "/open-apis/cardkit/v1/cards"]
    assert "⏳ 进行中" in created[0]["data"]
    api.calls.clear()
    await transport.round()
    await transport.round()
    assert _headings(api) == []

    old = datetime.now(UTC) - timedelta(minutes=liveness.QUIET_SECONDS // 60 + 1)
    await streams.update(
        db_session,
        row.task_id,
        activity={"at": liveness.iso(old), "label": "运行命令：跑测试"},
    )
    await db_session.commit()
    await transport.round()
    await transport.round()
    quiet = _headings(api)
    assert len(quiet) == 1 and quiet[0].startswith("⚠️ ") and "后没有新动作" in quiet[0]
    # 标题是 markdown，时间交给飞书按看的人设备时区显示。
    patched = [
        json.loads(body["partial_element"])["header"]["title"]
        for _, path, body in api.calls
        if path.endswith("/elements/thinking_panel")
    ]
    assert patched[0]["tag"] == "markdown" and "<local_datetime " in quiet[0]

    api.calls.clear()
    await streams.update(
        db_session,
        row.task_id,
        activity={"at": liveness.iso(datetime.now(UTC)), "label": "思考"},
    )
    await db_session.commit()
    await transport.round()
    back = _headings(api)
    assert len(back) == 1 and back[0].startswith("⏳ 进行中") and "（思考）" in back[0]


async def test_known_long_wait_is_not_reported_quiet(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    started = datetime.now(UTC) - timedelta(minutes=8)
    activity, _line = liveness.tool_activity("Bash", "", "gh run watch 42", started)
    await streams.update(db_session, row.task_id, activity=activity)
    await db_session.commit()
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    created = [body for _, path, body in api.calls if path == "/open-apis/cardkit/v1/cards"]
    assert "等 GitHub Actions 跑完" in created[0]["data"]
    assert "通常 5–10 分钟 · 预计" in created[0]["data"]
    assert "⚠️" not in created[0]["data"]


async def test_interrupted_turn_marks_card_and_mentions_requester_once(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    await db_session.execute(
        sa_update(TaskStream)
        .where(TaskStream.task_id == row.task_id)
        .values(
            reply_context={
                "chat_id": "oc1",
                "message_id": "om_in",
                "chat_type": "group",
                "requester_user_id": "u_asker",
            }
        )
    )
    await streams.complete(
        db_session,
        row.task_id,
        final_text="partial",
        activity=liveness.interrupted_activity({}, liveness.REASON_WORKER_LOST),
    )
    await db_session.commit()
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    await transport.round()
    cards = [body for _, path, body in api.calls if path == "/open-apis/cardkit/v1/cards/card1"]
    assert "❌ 已中断：处理进程失联" in cards[-1]["card"]["data"]
    assert '"color":"red"' in cards[-1]["card"]["data"]
    posts = [
        body
        for _, path, body in api.calls
        if path.endswith("/reply") and body.get("msg_type") == "post"
    ]
    assert len(posts) == 1
    assert '"user_id":"u_asker"' in posts[0]["content"]
    assert "处理进程失联" in posts[0]["content"]


class ImageAPI(FakeAPI):
    async def call(self, method, path, **kwargs):
        if path == "/open-apis/im/v1/images":
            self.calls.append((method, path, {"files": kwargs.get("files"), **kwargs["data"]}))
            return {"data": {"image_key": "img_v3_up"}}
        return await super().call(method, path, **kwargs)


def image_host():
    import httpx

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    return httpx.MockTransport(lambda request: httpx.Response(200, content=png))


async def test_final_answer_embeds_uploaded_image_and_keeps_download_link(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), ImageAPI()
    transport = FeishuTransport(
        factory,
        api,
        bot_id=bot.id,
        instance_id="old",
        generation=generation,
        image_transport=image_host(),
    )
    url = "https://oss.example/avatar.png?Signature=s"
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text=f"头像：![头像]({url})")
        await session.commit()
    await transport.round()
    # 流式期间不下载，远程图片先显示成链接，不是裂图。
    assert not [c for c in api.calls if c[1] == "/open-apis/im/v1/images"]
    streamed = [c[2]["content"] for c in api.calls if c[1].endswith("/elements/answer/content")]
    assert streamed[-1] == f"头像：[🖼️ 头像]({url})"
    async with factory() as session:
        await streams.complete(session, row.task_id, final_text=f"头像：![头像]({url})")
        await session.commit()
    await transport.round()
    uploads = [c for c in api.calls if c[1] == "/open-apis/im/v1/images"]
    assert len(uploads) == 1 and uploads[0][2]["image_type"] == "message"
    final = json.loads(
        next(c for c in reversed(api.calls) if c[0] == "PUT" and c[1].endswith("/cards/card1"))[2][
            "card"
        ]["data"]
    )
    assert final["body"]["elements"][1]["content"] == (
        f"头像：![头像](img_v3_up)\n[查看原图]({url})"
    )


async def test_fallback_post_sends_image_as_native_node(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), ImageAPI()
    transport = FeishuTransport(
        factory,
        api,
        bot_id=bot.id,
        instance_id="old",
        generation=generation,
        image_transport=image_host(),
    )
    url = "https://oss.example/chart.png"
    async with factory() as session:
        session.add(FeishuDelivery(task_id=row.task_id, fallback=True))
        await streams.complete(session, row.task_id, final_text=f"图表如下\n![图表]({url})")
        await session.commit()
    await transport.round()
    posts = [
        json.loads(c[2]["content"])
        for c in api.calls
        if c[1] == "/open-apis/im/v1/messages" and c[2].get("msg_type") == "post"
    ]
    assert posts[-1]["zh_cn"]["content"] == [
        [{"tag": "md", "text": "图表如下"}],
        [{"tag": "img", "image_key": "img_v3_up"}],
        [{"tag": "md", "text": f"[查看原图]({url})"}],
    ]


RICH_ANSWER = (
    "GMV 比上周 <font color='green'>↑12.6%</font>。\n\n"
    '```card:chart\n{"chart": "line", "title": "近 3 天", "x": ["a", "b", "c"], '
    '"series": [{"name": "GMV", "values": [1, 2, 3]}]}\n```'
)


def card_puts(api):
    return [
        json.loads(body["card"]["data"])
        for method, path, body in api.calls
        if method == "PUT" and path == "/open-apis/cardkit/v1/cards/card1"
    ]


def tags_of(node):
    if isinstance(node, dict):
        return ([node["tag"]] if "tag" in node else []) + [
            t for v in node.values() for t in tags_of(v)
        ]
    if isinstance(node, list):
        return [t for v in node for t in tags_of(v)]
    return []


async def finish(factory, row, answer):
    async with factory() as session:
        await streams.complete(session, row.task_id, final_text=answer)
        await session.commit()


class MembersAPI(FakeAPI):
    def __init__(self, *, denied=False):
        super().__init__()
        self.pages = []
        self.denied = denied

    async def call(self, method, path, **kwargs):
        if path != "/open-apis/im/v1/chats/oc1/members":
            return await super().call(method, path, **kwargs)
        assert method == "GET" and kwargs["params"]["member_id_type"] == "open_id"
        cursor = kwargs["params"].get("page_token")
        self.pages.append(cursor)
        if cursor is None:
            return {
                "data": {
                    "items": [
                        {"name": "小吴", "member_id": "ou_wu"},
                        {"name": "小李", "member_id": "ou_li1"},
                        {"name": "机器人", "member_id": "ou_bot", "is_agent": True},
                    ],
                    "has_more": True,
                    "page_token": "next",
                }
            }
        if self.denied:
            raise FeishuError(99991672)
        return {
            "data": {
                "items": [
                    {"name": "陈小明", "member_id": "ou_chen"},
                    {"name": "小李", "member_id": "ou_li2"},
                ],
                "has_more": False,
            }
        }


@pytest.mark.parametrize("also_notify", [False, True])
async def test_group_reply_highlights_asker_but_only_notifies_others(
    db_session, db_engine, also_notify
):
    bot, row, generation = await seed(db_session)
    row.reply_context = {
        **row.reply_context,
        "chat_type": "group",
        "requester_open_id": "ou_wu",
    }
    await db_session.commit()
    factory, api = make_session_factory(db_engine), MembersAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await finish(factory, row, "@小吴 收到。" + (" @陈小明 请看一下。" if also_notify else ""))
    await transport.round()
    await transport.round()
    [final] = card_puts(api)
    assert "<at id=ou_wu></at>" in str(final)
    posts = [b for _, _, b in api.calls if b.get("msg_type") == "post"]
    if also_notify:
        [post] = posts
        assert json.loads(post["content"])["zh_cn"]["content"][0] == [
            {"tag": "at", "user_id": "ou_chen"}
        ]
    else:
        assert not posts


@pytest.mark.parametrize("rich", [True, False])
async def test_group_mentions_highlight_and_notify_once_on_final(db_session, db_engine, rich):
    bot, row, generation = await seed(db_session)
    row.reply_context = {**row.reply_context, "chat_type": "group"}
    await streams.update(db_session, row.task_id, pending_text="@小李 草稿", thinking_md="@小李")
    await db_session.commit()
    factory, api = make_session_factory(db_engine), MembersAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    transport.rich_cards = rich
    await transport.round()
    assert not api.pages
    await finish(factory, row, "@小吴 已收到。\n\n@陈小明 请看一下。@小吴，稍等。")
    await transport.round()
    await transport.round()
    [final] = card_puts(api)
    content = "".join(e["content"] for e in final["body"]["elements"] if e["tag"] == "markdown")
    assert "<at id=ou_wu></at>" in content and "<at id=ou_chen></at>" in content
    assert "ou_" not in final["config"]["summary"]["content"]
    assert api.pages == [None, "next"]
    [(path, post)] = [(p, b) for _, p, b in api.calls if b.get("msg_type") == "post"]
    assert path == "/open-apis/im/v1/messages/om_1/reply"
    assert json.loads(post["content"])["zh_cn"]["content"][0] == [
        {"tag": "at", "user_id": "ou_wu"},
        {"tag": "at", "user_id": "ou_chen"},
    ]


@pytest.mark.parametrize(
    ("chat_type", "denied", "answer"),
    [
        ("single", False, "@小吴 私聊"),
        ("group", True, "@小吴 成员列表不全"),
        ("group", False, "@小李 @机器人 @所有人 @未知 @小吴甲"),
        ("group", False, "> 示例 `code` @小吴 不要提醒"),
        (
            "group",
            False,
            "test@小吴.com [@小吴](https://test.cn) `@小吴`\n\n> @小吴 引用\n\n```\n@小吴\n```",
        ),
    ],
)
async def test_no_unintended_mentions(db_session, db_engine, chat_type, denied, answer):
    bot, row, generation = await seed(db_session)
    row.reply_context = {**row.reply_context, "chat_type": chat_type}
    await db_session.commit()
    factory, api = make_session_factory(db_engine), MembersAPI(denied=denied)
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await finish(factory, row, answer)
    await transport.round()
    [final] = card_puts(api)
    assert "<at id=" not in str(final)
    assert not any(body.get("msg_type") == "post" for _, _, body in api.calls)
    if chat_type == "single":
        assert not api.pages
    if denied:
        assert api.pages == [None, "next"]
    if denied or answer.startswith("@小李"):
        body = final["body"]["elements"][-1]["content"]
        assert body == answer.replace("@", "")


async def test_mentions_on_continuation_cards_only_notify_once(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    row.reply_context = {**row.reply_context, "chat_type": "group"}
    await db_session.commit()
    factory, api = make_session_factory(db_engine), MembersAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await finish(factory, row, "@小吴 开始\n\n" + "内容\n\n" * 4000 + "@小吴 @陈小明 结束")
    await transport.round()
    extra = [
        b["content"]
        for _, p, b in api.calls
        if p.endswith("/messages") and b.get("msg_type") == "interactive"
    ]
    assert extra and "小吴 陈小明 结束" in extra[-1]
    assert all("<at " not in card for card in extra)
    [post] = [b for _, _, b in api.calls if b.get("msg_type") == "post"]
    assert post["content"].count('"tag":"at"') == 2


async def test_group_mentions_on_post_fallback_keep_images(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    row.reply_context = {**row.reply_context, "chat_type": "group"}
    db_session.add(FeishuDelivery(task_id=row.task_id, fallback=True))
    await db_session.commit()
    factory, api = make_session_factory(db_engine), MembersAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await finish(factory, row, "@小吴 请查收\n![图](img_v3_up)")
    await transport.round()
    [post] = [b for _, _, b in api.calls if b.get("msg_type") == "post"]
    rows = json.loads(post["content"])["zh_cn"]["content"]
    assert rows[0] == [{"tag": "at", "user_id": "ou_wu"}]
    assert rows[-1] == [{"tag": "img", "image_key": "img_v3_up"}]


async def test_final_answer_is_compiled_into_rich_card_with_summary(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    await finish(factory, row, RICH_ANSWER)
    await transport.round()
    [final] = card_puts(api)
    assert "chart" in tags_of(final)
    assert final["body"]["elements"][0]["tag"] == "collapsible_panel"
    assert final["config"]["summary"] == {"content": "GMV 比上周 ↑12.6%。"}
    settings = [
        json.loads(body["settings"])
        for method, path, body in api.calls
        if path == "/open-apis/cardkit/v1/cards/card1/settings"
    ]
    assert settings[-1]["config"] == {
        "streaming_mode": False,
        "summary": {"content": "GMV 比上周 ↑12.6%。"},
    }


async def test_rich_cards_switch_off_sends_plain_markdown_card(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    transport.rich_cards = False
    await transport.round()
    await finish(factory, row, RICH_ANSWER)
    await transport.round()
    [final] = card_puts(api)
    assert "chart" not in tags_of(final)
    body = json.dumps(final, ensure_ascii=False)
    assert "```card" not in body and "近 3 天" in body


async def test_rejected_rich_card_falls_back_to_plain_card_in_place(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class RejectRich(FakeAPI):
        async def call(self, method, path, **kwargs):
            body = kwargs.get("json") or {}
            if method == "PUT" and path.endswith("/cards/card1") and "chart" in json.dumps(body):
                self.calls.append((method, path, body))
                raise FeishuError(200220)
            return await super().call(method, path, **kwargs)

    api = RejectRich()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    await finish(factory, row, RICH_ANSWER)
    await transport.round()
    rich, plain = card_puts(api)
    assert "chart" in tags_of(rich) and "chart" not in tags_of(plain)
    async with factory() as session:
        assert (await session.get(TaskStream, row.task_id)).finish_pushed_at is not None
        assert not (await session.get(FeishuDelivery, row.task_id)).fallback
        assert await session.scalar(select(OutboxItem)) is None


async def test_long_answer_spills_into_continuation_cards(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    answer = "\n\n".join(f"## 第 {i} 节\n\n" + "很长的说明。" * 800 for i in range(12))
    await finish(factory, row, answer)
    await transport.round()
    async with factory() as session:
        more = list(await session.scalars(select(OutboxItem).order_by(OutboxItem.id)))
    assert more and all(item.payload["card"]["schema"] == "2.0" for item in more)
    assert [item.dedupe_key for item in more] == [
        f"{row.task_id}:more:{i}" for i in range(1, len(more) + 1)
    ]
    sent = [
        json.loads(body["content"])
        for _, path, body in api.calls
        if path == "/open-apis/im/v1/messages"
        and body.get("msg_type") == "interactive"
        and "schema" in json.loads(body["content"])
    ]
    assert len(sent) == len(more)
    assert "第 11 节" in json.dumps(sent[-1], ensure_ascii=False)


async def test_outbox_markdown_is_sent_as_card_and_falls_back_to_post(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="cron:1",
            target={"chat_id": "oc1"},
            payload={"markdown": RICH_ANSWER},
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    sends = [b for _, p, b in api.calls if p == "/open-apis/im/v1/messages"]
    cards = [json.loads(b["content"]) for b in sends if b["msg_type"] == "interactive"]
    assert any("chart" in tags_of(c) for c in cards)

    class RejectCards(FakeAPI):
        async def call(self, method, path, **kwargs):
            body = kwargs.get("json") or {}
            if body.get("msg_type") == "interactive" and "schema" in body.get("content", ""):
                self.calls.append((method, path, body))
                raise FeishuError(200220)
            return await super().call(method, path, **kwargs)

    api = RejectCards()
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="cron:2",
            target={"chat_id": "oc1"},
            payload={"markdown": RICH_ANSWER},
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    posts = [
        b for _, p, b in api.calls if p == "/open-apis/im/v1/messages" and b["msg_type"] == "post"
    ]
    assert posts and "```card" not in posts[0]["content"]
    async with factory() as session:
        item = await session.scalar(select(OutboxItem).where(OutboxItem.dedupe_key == "cron:2"))
        assert item.status == "sent"


async def test_a_reply_that_crashes_rendering_does_not_block_other_replies(
    db_session, db_engine, monkeypatch
):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    async with factory() as session:
        task = await tasks.enqueue(session, NewTask(bot_id=bot.id, kind="chat", payload={}))
        other = await streams.create(
            session,
            task_id=task.id,
            bot_id=bot.id,
            platform="feishu",
            stream_id="s2",
            reply_context={"chat_id": "oc2", "message_id": "om_in2"},
            lease_generation=generation,
            running_since=datetime.now(UTC),
        )
        await streams.update(session, task.id, pending_text="second", thinking_md="t")
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    real = transport.final_cards

    async def crash_first(thinking, answer, **kwargs):
        if answer == "poison":
            raise RuntimeError("renderer bug")
        return await real(thinking, answer, **kwargs)

    monkeypatch.setattr(transport, "final_cards", crash_first)
    await transport.round()
    await finish(factory, row, "poison")
    await finish(factory, other, "healthy answer")
    await transport.round()
    async with factory() as session:
        assert (await session.get(TaskStream, other.task_id)).finish_pushed_at is not None
        broken = await session.get(FeishuDelivery, row.task_id)
        assert broken.failures == 1 and broken.last_error == "RuntimeError"


async def test_rejected_continuation_card_is_resent_as_its_own_text_only(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class RejectContinuation(FakeAPI):
        async def call(self, method, path, **kwargs):
            body = kwargs.get("json") or {}
            content = body.get("content", "")
            if body.get("msg_type") == "interactive" and "第 11 节" in content:
                self.calls.append((method, path, body))
                raise FeishuError(230099)
            return await super().call(method, path, **kwargs)

    api = RejectContinuation()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    answer = "\n\n".join(f"## 第 {i} 节\n\n" + "很长的说明。" * 800 for i in range(12))
    await finish(factory, row, answer)
    await transport.round()
    posts = [
        b["content"]
        for _, p, b in api.calls
        if p == "/open-apis/im/v1/messages" and b.get("msg_type") == "post"
    ]
    assert posts and all("第 0 节" not in p for p in posts)
    assert any("第 11 节" in p for p in posts)
    async with factory() as session:
        assert {i.status for i in await session.scalars(select(OutboxItem))} == {"sent"}


async def test_outbox_rejection_mid_series_resends_only_that_card(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class RejectSecond(FakeAPI):
        async def call(self, method, path, **kwargs):
            body = kwargs.get("json") or {}
            if body.get("msg_type") == "interactive" and "第 6 节" in body.get("content", ""):
                self.calls.append((method, path, body))
                raise FeishuError(200860)
            return await super().call(method, path, **kwargs)

    api = RejectSecond()
    text = "\n\n".join(f"## 第 {i} 节\n\n" + "定时任务结果。" * 700 for i in range(10))
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="cron:long",
            target={"chat_id": "oc1"},
            payload={"markdown": text},
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    sent = [b for _, p, b in api.calls if p == "/open-apis/im/v1/messages"]
    posts = [b["content"] for b in sent if b["msg_type"] == "post"]
    cards = [b["content"] for b in sent if b["msg_type"] == "interactive"]
    assert posts and all("第 0 节" not in p for p in posts)
    assert any("第 6 节" in p for p in posts)
    assert sum("第 0 节" in c for c in cards) == 1


def batch_actions(api):
    return [
        json.loads(body["actions"])
        for method, path, body in api.calls
        if path == "/open-apis/cardkit/v1/cards/card1/batch_update"
    ]


def content_puts(api, element_id=None):
    return [
        (path.split("/elements/")[1].split("/")[0], body["content"])
        for method, path, body in api.calls
        if method == "PUT"
        and path.endswith("/content")
        and (element_id is None or f"/elements/{element_id}/" in path)
    ]


async def test_finished_block_is_inserted_while_streaming(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    chart = '```card:chart\n{"chart": "bar", "x": ["a", "b"], "series": [{"values": [1, 2]}]}\n```'
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text=f"结论先行。\n\n{chart}\n\n后文")
        await session.commit()
    await transport.round()
    [actions] = batch_actions(api)
    added = [e for a in actions if a["action"] == "add_elements" for e in a["params"]["elements"]]
    assert "chart" in tags_of(added)
    # 图表后面的正文是一个新的正文段，之后在它上面继续打字。
    text_ids = [e["element_id"] for e in added if e["tag"] == "markdown"]
    async with factory() as session:
        await streams.update(
            session, row.task_id, pending_text=f"结论先行。\n\n{chart}\n\n后文继续写"
        )
        await session.commit()
    await transport.round()
    assert content_puts(api, text_ids[-1])[-1][1] == "后文继续写"
    async with factory() as session:
        layout = (await session.get(FeishuDelivery, row.task_id)).layout
    assert [u["kind"] for u in layout["units"]] == ["text", "block", "text"]


async def test_unchanged_thinking_is_not_pushed_again(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text="hello world")
        await session.commit()
    await transport.round()
    assert len(content_puts(api, "thinking")) == 1


async def test_layout_drift_rebuilds_the_streaming_card(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class DriftOnce(FakeAPI):
        failed = False

        async def call(self, method, path, **kwargs):
            if path.endswith("/batch_update") and not self.failed:
                self.failed = True
                self.calls.append((method, path, kwargs.get("json") or {}))
                raise FeishuError(300314)
            return await super().call(method, path, **kwargs)

    api = DriftOnce()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        await streams.update(
            session,
            row.task_id,
            pending_text='前文\n\n```card:note\n{"text": "口径"}\n```\n\n后文',
        )
        await session.commit()
    await transport.round()
    [rebuilt] = card_puts(api)
    assert rebuilt["config"]["streaming_mode"] is True
    body = json.dumps(rebuilt, ensure_ascii=False)
    assert "口径" in body and "后文" in body
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.failures == 0 and len(delivery.layout["units"]) == 3


async def test_closed_stream_is_reopened_and_text_retried(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class ClosedOnce(FakeAPI):
        closed = True

        async def call(self, method, path, **kwargs):
            if path.endswith("/elements/answer/content") and self.closed:
                self.closed = False
                self.calls.append((method, path, kwargs.get("json") or {}))
                raise FeishuError(200850)
            return await super().call(method, path, **kwargs)

    api = ClosedOnce()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    settings = [
        json.loads(body["settings"]) for _, path, body in api.calls if path.endswith("/settings")
    ]
    assert settings and settings[-1]["config"]["streaming_mode"] is True
    assert content_puts(api, "answer")[-1][1] == "hello"
    sequences = [body["sequence"] for _, _, body in api.calls if "sequence" in body]
    assert sequences == sorted(set(sequences))


async def test_sequence_conflict_bumps_the_local_sequence(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class Behind(FakeAPI):
        async def call(self, method, path, **kwargs):
            if path.endswith("/content"):
                self.calls.append((method, path, kwargs.get("json") or {}))
                raise FeishuError(300317)
            return await super().call(method, path, **kwargs)

    transport = FeishuTransport(
        factory, Behind(), bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.sequence >= 1000 and delivery.failures == 1


class CardKit(FakeAPI):
    """记住卡片上根层级的组件：删不存在的、插到不存在的位置、写不存在的正文都按飞书报错。"""

    def __init__(self):
        super().__init__()
        self.roots: list[str] = []
        self.text: dict[str, str] = {}

    def _load(self, card):
        self.roots = [e["element_id"] for e in card["body"]["elements"]]
        self.text = {
            e["element_id"]: e["content"]
            for e in card["body"]["elements"]
            if e["tag"] == "markdown"
        }

    async def call(self, method, path, **kwargs):
        body = kwargs.get("json") or {}
        if path == "/open-apis/cardkit/v1/cards" and method == "POST":
            self._load(json.loads(body["data"]))
        elif method == "PUT" and path == "/open-apis/cardkit/v1/cards/card1":
            card = json.loads(body["card"]["data"])
            from coreman.core.feishu_cards.sanitize import validate_card

            if validate_card(card):
                self.calls.append((method, path, body))
                raise FeishuError(200220)
            self._load(card)
        elif path.endswith("/batch_update"):
            from coreman.core.feishu_cards.compile import card_shell
            from coreman.core.feishu_cards.sanitize import validate_card

            for action in json.loads(body["actions"]):
                params = action["params"]
                if action["action"] == "delete_elements":
                    if any(i not in self.roots for i in params["element_ids"]):
                        self.calls.append((method, path, body))
                        raise FeishuError(300314)
                    self.roots = [i for i in self.roots if i not in params["element_ids"]]
                else:
                    target = params["target_element_id"]
                    elements = params["elements"]
                    if target not in self.roots or validate_card(card_shell(elements)):
                        self.calls.append((method, path, body))
                        raise FeishuError(300315)
                    at = self.roots.index(target) + 1
                    self.roots[at:at] = [e["element_id"] for e in elements]
                    for e in elements:
                        if e["tag"] == "markdown":
                            self.text[e["element_id"]] = e["content"]
        elif method == "PUT" and path.endswith("/content"):
            element = path.split("/elements/")[1].split("/")[0]
            if element != "thinking" and element not in self.roots:
                self.calls.append((method, path, body))
                raise FeishuError(300314)
            self.text[element] = body["content"]
        return await super().call(method, path, **kwargs)


async def stream_steps(factory, transport, row, texts, thinking="think"):
    for pending in texts:
        async with factory() as session:
            await streams.update(session, row.task_id, pending_text=pending, thinking_md=thinking)
            await session.commit()
        await transport.round()
        async with factory() as session:
            delivery = await session.get(FeishuDelivery, row.task_id)
            assert delivery.failures == 0, delivery.last_error


async def test_thinking_only_first_push_keeps_the_answer_placeholder(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), CardKit()
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text="")
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    await stream_steps(factory, transport, row, ["", "第一句", "第一句，第二句"], thinking="step 2")
    assert "answer" in api.roots
    assert api.text["answer"] == "第一句，第二句"


async def test_reply_opening_with_a_header_streams_normally(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), CardKit()
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text="")
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    header = '```card:header\n{"title": "日报"}\n```\n\n'
    await stream_steps(
        factory, transport, row, [header[:20], header, header + "正文开始", header + "正文开始了"]
    )
    assert api.text["answer"] == "正文开始了"


async def test_samples_stream_without_layout_errors(db_session, db_engine):
    from coreman.core.feishu_cards.samples import SAMPLES

    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), CardKit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    text = "".join(SAMPLES.values())
    await stream_steps(factory, transport, row, [text[:end] for end in range(40, len(text), 90)])
    assert not [
        c for c in api.calls if c[1] == "/open-apis/cardkit/v1/cards/card1" and c[0] == "PUT"
    ]


async def test_half_chart_over_quota_is_not_nested_in_a_row(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), CardKit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    chart = (
        '```card:chart\n{"chart": "bar", "size": "half", "x": ["a", "b"], '
        '"series": [{"values": [1, 2]}]}\n```'
    )
    text = "\n\n".join([chart] * 8)
    await stream_steps(
        factory, transport, row, [text[:end] for end in range(60, len(text) + 60, 60)]
    )
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert not delivery.layout.get("paused")


async def test_sent_messages_are_archived_for_later_quotes(db_session, db_engine):
    """流式回复收尾时存下终稿正文，出站消息发出时存下里面的文字；思考过程不进存档。"""
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        # 流式卡片发出时只是卡片实体引用，还没有正文可存。
        assert await session.get(FeishuSentMessage, (bot.id, "om_1")) is None
        await streams.complete(session, row.task_id, final_text="最终答案")
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="cron:1",
            target={"chat_id": "oc1"},
            payload={"markdown": "定时结果 42"},
        )
        await session.commit()
    await transport.round()
    async with factory() as session:
        rows = {r.message_id: r for r in (await session.scalars(select(FeishuSentMessage)))}
    assert rows.pop("om_1").text == "最终答案"
    assert [r.text for r in rows.values()] == ["定时结果 42"]
    assert all(r.chat_id == "oc1" for r in rows.values())


async def test_sent_archive_records_the_work_task_the_reply_answered(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    async with factory() as session:
        stream = await session.get(TaskStream, row.task_id)
        stream.reply_context = {**stream.reply_context, "_work_code": "T-7"}
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        await streams.complete(session, row.task_id, final_text="结果")
        await session.commit()
    await transport.round()
    async with factory() as session:
        saved = await session.get(FeishuSentMessage, (bot.id, "om_1"))
    assert saved is not None and saved.work_code == "T-7"


async def test_observe_turn_sends_only_the_final_and_never_no_reply(db_session, db_engine):
    from coreman.core.chat.group_observe import NO_REPLY

    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        stream = await session.get(TaskStream, row.task_id)
        stream.reply_context = {**stream.reply_context, "_observe": True}
        await session.commit()
    api = FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    # 插话回合不出「思考中」卡片，也不加表情。
    assert api.calls == []
    async with factory() as session:
        await streams.complete(session, row.task_id, final_text=NO_REPLY)
        await session.commit()
    await transport.round()
    assert api.calls == []
    async with factory() as session:
        done = await session.get(TaskStream, row.task_id, populate_existing=True)
        assert done.finish_pushed_at is not None


class _ReactionAPI(FakeAPI):
    async def call(self, method, path, **kwargs):
        if "/reactions" in path:
            self.calls.append((method, path, kwargs.get("json")))
            return {"data": {"reaction_id": "reaction1"}}
        return await super().call(method, path, **kwargs)


async def _dispatch_stream(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        stream = await session.get(TaskStream, row.task_id)
        stream.reply_context = {**stream.reply_context, "_observe": True, "_dispatch": True}
        await session.commit()
    api = _ReactionAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    return factory, api, transport, row


def _reactions(api, method):
    return [path for m, path, _ in api.calls if m == method and "/reactions" in path]


async def test_dispatch_turn_shows_typing_at_once_and_clears_it_when_silent(db_session, db_engine):
    from coreman.core.chat.group_observe import NO_REPLY

    factory, api, transport, row = await _dispatch_stream(db_session, db_engine)
    await transport.round()
    # 调度回合一开始就在原消息上打「处理中」，但不出「思考中」卡片。
    assert len(_reactions(api, "POST")) == 1
    assert all("/reactions" in path for _, path, _ in api.calls)
    async with factory() as session:
        await streams.complete(session, row.task_id, final_text=NO_REPLY)
        await session.commit()
    await transport.round()
    assert len(_reactions(api, "DELETE")) == 1  # 决定不说话：表情撤掉
    assert all("/reactions" in path for _, path, _ in api.calls)  # 也不往群里发东西
    async with factory() as session:
        done = await session.get(TaskStream, row.task_id, populate_existing=True)
        assert done.finish_pushed_at is not None


async def test_dispatch_turn_clears_typing_after_its_line_is_sent(db_session, db_engine):
    factory, api, transport, row = await _dispatch_stream(db_session, db_engine)
    await transport.round()
    assert len(_reactions(api, "POST")) == 1
    async with factory() as session:
        await streams.complete(session, row.task_id, final_text="交给 @数据助手 了：查退货率")
        await session.commit()
    for _ in range(3):
        await transport.round()
    assert any("/reactions" not in path for _, path, _ in api.calls)  # 安排的那一行发出去了
    assert len(_reactions(api, "POST")) == 1 and len(_reactions(api, "DELETE")) == 1


async def _instant_acks(transport, monkeypatch, *message_ids, humans=1):
    from coreman.core.chat import dispatch

    async def human_count_with(client, bot_id, chat_id):
        return humans

    monkeypatch.setattr(dispatch, "human_count_with", human_count_with)
    for mid in message_ids:
        transport.acks.start("oc1", mid)
    await asyncio.gather(*list(transport.acks._tasks))


async def test_single_person_group_gets_the_emoji_on_receipt_and_loses_it_with_the_line(
    db_session, db_engine, monkeypatch
):
    factory, api, transport, row = await _dispatch_stream(db_session, db_engine)
    # 网关收到这一批的两句就打表情；第三句在调度回合之后才到，属于下一批。
    await _instant_acks(transport, monkeypatch, "om_0", "om_in", "om_next")
    assert len(_reactions(api, "POST")) == 3
    await transport.round()
    assert len(_reactions(api, "POST")) == 3  # 调度回合不再另打
    async with factory() as session:
        await streams.complete(session, row.task_id, final_text="交给 @数据助手 了：查退货率")
        await session.commit()
    for _ in range(3):
        await transport.round()
    deleted = _reactions(api, "DELETE")
    assert len(deleted) == 2 and not any(api_id("om_next") in p for p in deleted)
    assert len(_reactions(api, "POST")) == 3  # 发安排的那一行时也没再打
    assert transport.acks.has("oc1", "om_next") and not transport.acks.has("oc1", "om_in")


async def test_emoji_on_receipt_is_cleared_when_the_dispatcher_stays_silent(
    db_session, db_engine, monkeypatch
):
    from coreman.core.chat.group_observe import NO_REPLY

    factory, api, transport, row = await _dispatch_stream(db_session, db_engine)
    await _instant_acks(transport, monkeypatch, "om_in")
    async with factory() as session:
        await streams.complete(session, row.task_id, final_text=NO_REPLY)
        await session.commit()
    await transport.round()
    assert len(_reactions(api, "POST")) == 1 and len(_reactions(api, "DELETE")) == 1
    assert all("/reactions" in path for _, path, _ in api.calls)


async def test_groups_with_several_people_get_no_emoji_on_receipt(
    db_session, db_engine, monkeypatch
):
    _, api, transport, _ = await _dispatch_stream(db_session, db_engine)
    await _instant_acks(transport, monkeypatch, "om_in", humans=3)
    assert api.calls == [] and not transport.acks.has("oc1", "om_in")


async def test_stale_emoji_on_receipt_is_cleared_after_a_while(db_session, db_engine, monkeypatch):
    from coreman.runtime.gateway_feishu import acks

    _, api, transport, _ = await _dispatch_stream(db_session, db_engine)
    await _instant_acks(transport, monkeypatch, "om_in")
    monkeypatch.setattr(acks, "ACK_TTL_SECONDS", -1)
    await transport.round()
    assert len(_reactions(api, "DELETE")) == 1 and not transport.acks.has("oc1", "om_in")


async def test_outbox_short_reply_quotes_the_message_it_answers(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="observe:1",
            target={"chat_id": "oc1", "message_id": "om_9"},
            payload={"text": "我看一下。", "_reply": True},
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    target = f"/open-apis/im/v1/messages/{api_id('om_9')}/reply"
    (body,) = [b for _, p, b in api.calls if p == target]
    assert body["msg_type"] == "text" and json.loads(body["content"]) == {"text": "我看一下。"}


async def _direct_card_round(db_session, db_engine, api, payload):
    bot, _row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="direct:1",
            target={"user_id": "human"},
            payload={"card": {"title": "t", "task_id": "x"}, **payload},
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    return factory


class DmUnreachable(FakeAPI):
    async def call(self, method, path, **kwargs):
        if (kwargs.get("params") or {}).get("receive_id_type") == "user_id":
            self.calls.append((method, path, kwargs.get("json") or {}))
            raise FeishuError(230013)
        return await super().call(method, path, **kwargs)


async def test_card_is_sent_to_a_user_id(db_session, db_engine):
    class Capture(FakeAPI):
        async def call(self, method, path, **kwargs):
            self.params = getattr(self, "params", []) + [kwargs.get("params")]
            return await super().call(method, path, **kwargs)

    api = Capture()
    await _direct_card_round(db_session, db_engine, api, {})
    sent = [
        b
        for _, p, b in api.calls
        if p == "/open-apis/im/v1/messages" and b["msg_type"] == "interactive"
    ]
    assert len(sent) == 1
    assert {"receive_id_type": "user_id"} in api.params
    assert sent[0]["receive_id"] == "human"


async def test_unreachable_dm_falls_back_to_a_group_notice(db_session, db_engine):
    api = DmUnreachable()
    factory = await _direct_card_round(
        db_session,
        db_engine,
        api,
        {"_dm_fallback": {"chat_id": "oc1", "user_id": "human", "text": "请私聊授权"}},
    )
    posts = [
        b for _, p, b in api.calls if p == "/open-apis/im/v1/messages" and b["msg_type"] == "post"
    ]
    assert len(posts) == 1
    assert json.loads(posts[0]["content"])["zh_cn"]["content"][0] == [
        {"tag": "at", "user_id": "human"}
    ]
    async with factory() as session:
        item = await session.scalar(select(OutboxItem).where(OutboxItem.dedupe_key == "direct:1"))
        assert item.status == "sent"


async def test_unreachable_dm_without_fallback_still_fails(db_session, db_engine):
    api = DmUnreachable()
    factory = await _direct_card_round(db_session, db_engine, api, {})
    assert not [b for _, p, b in api.calls if b.get("msg_type") == "post"]
    async with factory() as session:
        item = await session.scalar(select(OutboxItem).where(OutboxItem.dedupe_key == "direct:1"))
        assert item.status != "sent"


PLAN = [
    {"text": "读取订单", "status": "completed"},
    {"text": "汇总", "status": "in_progress"},
]


def element_calls(api, method):
    return [
        body
        for m, path, body in api.calls
        if m == method
        and path.startswith("/open-apis/cardkit/v1/cards/card1/elements")
        and not path.endswith("/content")
    ]


async def test_plan_box_is_inserted_then_replaced_and_kept_in_the_final(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        await streams.update(session, row.task_id, plan=PLAN, pending_text="hello!")
        await session.commit()
    await transport.round()
    [insert] = element_calls(api, "POST")
    assert insert["type"] == "insert_after" and insert["target_element_id"] == "thinking_panel"
    [box] = json.loads(insert["elements"])
    assert box["element_id"] == "plan_box"
    assert [e["checked"] for e in box["elements"] if e["tag"] == "checker"] == [True, False]
    # 清单没变：不再推。
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text="hello!!")
        await session.commit()
    await transport.round()
    assert len(element_calls(api, "POST")) == 1 and not element_calls(api, "PUT")
    done = [{**item, "status": "completed"} for item in PLAN]
    async with factory() as session:
        await streams.update(session, row.task_id, plan=done)
        await session.commit()
    await transport.round()
    [replace] = element_calls(api, "PUT")
    assert "**任务清单** 2/2" in replace["element"]
    await finish(factory, row, "完成了。")
    await transport.round()
    final = card_puts(api)[-1]
    assert [e["element_id"] for e in final["body"]["elements"][:2]] == [
        "thinking_panel",
        "plan_box",
    ]


class PlanCardKit(CardKit):
    """另外认插入组件接口：按 insert_after 放进根层级。"""

    async def call(self, method, path, **kwargs):
        body = kwargs.get("json") or {}
        if method == "POST" and path == "/open-apis/cardkit/v1/cards/card1/elements":
            at = self.roots.index(body["target_element_id"]) + 1
            self.roots[at:at] = [e["element_id"] for e in json.loads(body["elements"])]
        return await super().call(method, path, **kwargs)


async def test_answer_streams_below_the_plan(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), PlanCardKit()
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text="")
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    async with factory() as session:
        await streams.update(session, row.task_id, plan=PLAN)
        await session.commit()
    await transport.round()
    chart = '```card:chart\n{"chart": "bar", "x": ["a", "b"], "series": [{"values": [1, 2]}]}\n```'
    await stream_steps(factory, transport, row, ["结论。", f"结论。\n\n{chart}\n\n后文"])
    assert api.roots[:2] == ["thinking_panel", "plan_box"]
    assert len(api.roots) > 3


async def test_stream_card_has_a_stop_button_only_for_a_requester(db_session, db_engine):
    """有提问人的对话回复：「停止」在思考面板里「查看完整思考过程」后面；终稿里没有。"""
    bot, row, generation = await seed(db_session)
    await db_session.execute(
        sa_update(TaskStream)
        .where(TaskStream.task_id == row.task_id)
        .values(
            reply_context={**row.reply_context, "requester_user_id": "u1"},
            session_url="https://example.com/session/1",
        )
    )
    await db_session.commit()
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    (created,) = [b for _, p, b in api.calls if p == "/open-apis/cardkit/v1/cards"]
    elements = json.loads(created["data"])["body"]["elements"]
    panel = elements[0]
    assert panel["element_id"] == "thinking_panel"
    assert all(e.get("element_id") != "stop_button" for e in elements[1:])
    (row_of_buttons,) = [e for e in panel["elements"] if e["tag"] == "column_set"]
    link, stop = [c["elements"][0] for c in row_of_buttons["columns"]]
    assert link["element_id"] == "session_link"
    assert stop["element_id"] == "stop_button"
    assert stop["behaviors"][0]["value"] == {
        "task_id": f"stop@{row.task_id}",
        "event_key": "stream_stop",
    }
    await streams.update(db_session, row.task_id, pending_text="hello\n\n```card:note\n")
    await db_session.commit()
    await transport.round()
    inserts = [
        a["params"]
        for _, p, b in api.calls
        if p.endswith("/batch_update")
        for a in json.loads(b["actions"])
        if a["action"] == "add_elements"
    ]
    assert all(i["type"] == "insert_after" for i in inserts)
    assert all(i["target_element_id"] != "stop_button" for i in inserts)
    await streams.complete(db_session, row.task_id, final_text="done")
    await db_session.commit()
    await transport.round()
    final = [b for _, p, b in api.calls if p == "/open-apis/cardkit/v1/cards/card1"][-1]
    assert "stop_button" not in final["card"]["data"]


async def test_stream_card_without_requester_has_no_stop_button(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    (created,) = [b for _, p, b in api.calls if p == "/open-apis/cardkit/v1/cards"]
    assert "stop_button" not in created["data"]


def _previews(api):
    return [
        json.loads(body["settings"])["config"].get("summary", {}).get("content")
        for _, path, body in api.calls
        if path.endswith("/settings")
    ]


async def test_message_list_preview_follows_the_last_action(db_session, db_engine):
    """流式期间预览换成最后动作，没变不再改；收尾换成结论。"""
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    assert _previews(api) == []  # 还没有动作：保留飞书默认的「生成中」
    await streams.update(
        db_session,
        row.task_id,
        activity={"at": liveness.iso(datetime.now(UTC)), "label": "查网页：订单接口文档"},
    )
    await db_session.commit()
    await transport.round()
    await transport.round()
    assert _previews(api) == ["⏳ 查网页：订单接口文档"]
    await streams.complete(db_session, row.task_id, final_text="订单接口已经查好了。")
    await db_session.commit()
    await transport.round()
    assert _previews(api)[-1] == "订单接口已经查好了。"


async def test_final_without_text_overrides_the_progress_preview(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    await streams.update(
        db_session,
        row.task_id,
        activity={"at": liveness.iso(datetime.now(UTC)), "label": "运行命令：跑测试"},
    )
    await db_session.commit()
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    await streams.complete(db_session, row.task_id, final_text="")
    await db_session.commit()
    await transport.round()
    assert _previews(api)[0] == "⏳ 运行命令：跑测试"
    assert _previews(api)[-1] == "已回复"


async def _new_session_round(db_session, db_engine, api, *, single):
    bot, _row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="new-session:1",
            target={"chat_id": "oc1", "message_id": "om_cmd"},
            payload={
                "_new_session": {
                    "single": single,
                    "label": "新会话",
                    "hint": "之前的对话不再作为上下文",
                },
                "text": "✅ 会话已重置，开始新的对话。",
            },
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()


async def test_new_session_in_private_chat_is_a_system_divider(db_session, db_engine):
    api = FakeAPI()
    await _new_session_round(db_session, db_engine, api, single=True)
    (body,) = [b for _, p, b in api.calls if p == "/open-apis/im/v1/messages"]
    assert body["msg_type"] == "system" and body["receive_id"] == "oc1"
    assert json.loads(body["content"]) == {
        "type": "divider",
        "params": {"divider_text": {"text": "新会话"}},
        "options": {"need_rollup": True},
    }


async def test_new_session_divider_refused_falls_back_to_text(db_session, db_engine):
    class NoSystem(FakeAPI):
        async def call(self, method, path, **kwargs):
            if (kwargs.get("json") or {}).get("msg_type") == "system":
                self.calls.append((method, path, kwargs.get("json")))
                raise FeishuError(99991672)
            return await super().call(method, path, **kwargs)

    api = NoSystem()
    await _new_session_round(db_session, db_engine, api, single=True)
    sent = [b for _, p, b in api.calls if p == "/open-apis/im/v1/messages"]
    assert [b["msg_type"] for b in sent] == ["system", "text"]
    assert json.loads(sent[-1]["content"]) == {"text": "✅ 会话已重置，开始新的对话。"}
    async with make_session_factory(db_engine)() as session:
        item = await session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key == "new-session:1")
        )
        assert item.status == "sent"


async def test_new_session_in_group_is_a_grey_card_quoting_the_command(db_session, db_engine):
    api = FakeAPI()
    await _new_session_round(db_session, db_engine, api, single=False)
    target = f"/open-apis/im/v1/messages/{api_id('om_cmd')}/reply"
    (body,) = [b for _, p, b in api.calls if p == target]
    assert body["msg_type"] == "interactive"
    card = json.loads(body["content"])
    assert card["config"]["summary"] == {"content": "新会话"}
    assert "—— 新会话 ——" in card["body"]["elements"][0]["content"]


async def test_reply_file_is_sent_as_a_file_message_quoting_the_question(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="7:file:0",
            target={"chat_id": "oc1", "message_id": "om_q"},
            payload={"_file": {"file_key": "file_v3_abc", "name": "a.csv", "size": 3}},
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    target = f"/open-apis/im/v1/messages/{api_id('om_q')}/reply"
    (body,) = [b for _, p, b in api.calls if p == target]
    assert body["msg_type"] == "file"
    assert json.loads(body["content"]) == {"file_key": "file_v3_abc"}


async def _long_running(db_session, row, chat_type: str) -> None:
    await db_session.execute(
        sa_update(TaskStream)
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
    await db_session.commit()


async def test_long_private_reply_gets_a_pin_but_no_feed_card(db_session, db_engine):
    """私聊：那一行自己显示进展，不建消息流卡片；做完临时置顶，6 小时后或下次来问取消。"""
    bot, row, generation = await seed(db_session)
    await _long_running(db_session, row, "single")
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    await streams.complete(db_session, row.task_id, final_text="做完了")
    await db_session.commit()
    await transport.round()
    assert not [p for _, p, _ in api.calls if "app_feed_card" in p]
    pins = [b for m, p, b in api.calls if p == "/open-apis/im/v2/feed_cards/bot_time_sentive"]
    assert pins == [{"time_sensitive": True, "user_ids": ["u1"]}]
    async with factory() as session:
        unpin = await session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key == f"unpin:{row.task_id}")
        )
        assert unpin.payload == {"_unpin": "u1"} and unpin.not_before > datetime.now(UTC)
        unpin.not_before = datetime.now(UTC)
        await session.commit()
    await transport.round()
    pins = [b for m, p, b in api.calls if p == "/open-apis/im/v2/feed_cards/bot_time_sentive"]
    assert pins[-1] == {"time_sensitive": False, "user_ids": ["u1"]}


async def test_long_group_reply_reuses_one_feed_card_per_chat(db_session, db_engine):
    """群聊跑满 1 分钟：这个群的那张卡片改成「进行中」（不提醒、点开不删）；做完稍后删，不置顶。"""
    bot, row, generation = await seed(db_session)
    await _long_running(db_session, row, "group")
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    [put] = [b for m, p, b in api.calls if m == "PUT" and p.endswith("app_feed_card/batch")]
    entry = put["feed_cards"][0]
    card = entry["app_feed_card"]
    assert card["biz_id"] == feishu_open.chat_biz("oc_g1") and entry["user_id"] == "u1"
    assert card["status_label"] == {"text": "进行中", "type": "primary"}
    assert "103" not in entry["update_fields"] and "102" in entry["update_fields"]
    assert card["link"]["link"] == "http://localhost/api/feishu/open?chat=oc_g1"
    await transport.round()
    assert len([1 for m, p, _ in api.calls if m == "PUT" and "app_feed_card" in p]) == 1
    await streams.complete(db_session, row.task_id, final_text="做完了")
    await db_session.commit()
    await transport.round()
    # 收尾不当场删：留给「已完成」先到；这一轮没有改成「已完成」，到点就删。
    assert not [b for m, p, b in api.calls if m == "DELETE"]
    async with factory() as session:
        end = await session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key == f"feed_end:{row.task_id}")
        )
        assert end.not_before > datetime.now(UTC)
        end.not_before = datetime.now(UTC)
        await session.commit()
    await transport.round()
    deleted = [b for m, p, b in api.calls if m == "DELETE"]
    assert deleted == [{"feed_cards": [{"biz_id": feishu_open.chat_biz("oc_g1"), "user_id": "u1"}]}]
    assert not [p for _, p, _ in api.calls if p == "/open-apis/im/v2/feed_cards/bot_time_sentive"]


async def test_finished_card_is_not_deleted_once_it_became_the_done_card(db_session, db_engine):
    """「已完成」改写先于收尾删卡到达：卡片留着，由到期清理删。"""
    bot, row, generation = await seed(db_session)
    await _long_running(db_session, row, "group")
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    await streams.complete(db_session, row.task_id, final_text="做完了")
    await db_session.commit()
    await transport.round()
    await _long_done_item(factory, bot, group=True, task_id=row.task_id)
    await transport.round()
    async with factory() as session:
        end = await session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key == f"feed_end:{row.task_id}")
        )
        end.not_before = datetime.now(UTC)
        await session.commit()
    transport._feed_owner.clear()  # 网关重启过也一样：看的是这一轮有没有改成「已完成」
    await transport.round()
    assert not [b for m, p, b in api.calls if m == "DELETE"]


class NotCreatedYet(FakeAPI):
    """改写时卡片还不存在（failed_cards reason 2）：要改成新建。"""

    async def call(self, method, path, **kwargs):
        if method == "PUT" and path.endswith("app_feed_card/batch"):
            self.calls.append((method, path, kwargs.get("json") or {}))
            return {"data": {"failed_cards": [{"biz_id": "x", "user_id": "u1", "reason": 2}]}}
        return await super().call(method, path, **kwargs)


async def test_feed_card_is_created_when_there_is_none_to_update(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    await _long_running(db_session, row, "group")
    factory, api = make_session_factory(db_engine), NotCreatedYet()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    [created] = [b for m, p, b in api.calls if m == "POST" and p.endswith("app_feed_card")]
    assert created["app_feed_card"]["biz_id"] == feishu_open.chat_biz("oc_g1")
    assert created["app_feed_card"]["notify"] == {"close_notify": True}


async def test_short_or_group_replies_get_no_feed_card_or_pin(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    await db_session.execute(
        sa_update(TaskStream)
        .where(TaskStream.task_id == row.task_id)
        .values(
            running_since=datetime.now(UTC) - timedelta(minutes=4),
            reply_context={"chat_id": "oc1", "chat_type": "group", "requester_user_id": "u1"},
        )
    )
    await db_session.commit()
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await streams.complete(db_session, row.task_id, final_text="好了")
    await db_session.commit()
    await transport.round()
    assert not [p for _, p, _ in api.calls if "feed_card" in p]


async def test_confirm_card_gets_a_waiting_feed_card_until_it_is_answered(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    card = {
        "schema": "2.0",
        "header": {"title": {"tag": "plain_text", "content": "确认修改订单备注"}},
        "body": {
            "elements": [
                {
                    "tag": "button",
                    "behaviors": [
                        {
                            "type": "callback",
                            "value": {"event_key": "systems_write", "level": "confirm:s1"},
                        }
                    ],
                }
            ]
        },
        "task_id": "personal:1",
    }
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="confirm:1",
            target={"user_id": "u1"},
            payload={"card": card},
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    [created] = [b for m, p, b in api.calls if p == "/open-apis/im/v2/app_feed_card"]
    assert created["app_feed_card"]["status_label"] == {"text": "待确认", "type": "danger"}
    assert created["app_feed_card"]["preview"] == "确认修改订单备注"
    async with factory() as session:
        sent = await session.scalar(select(OutboxItem).where(OutboxItem.dedupe_key == "confirm:1"))
        mid = sent.payload["_feishu_message_id"]
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="card_update",
            dedupe_key="confirm:1:update",
            target={"message_id": mid},
            payload={"card": {**card, "body": {"elements": []}}},
        )
        await session.commit()
    await transport.round()
    deleted = [b for m, p, b in api.calls if m == "DELETE"]
    assert deleted == [
        {"feed_cards": [{"biz_id": created["app_feed_card"]["biz_id"], "user_id": "u1"}]}
    ]


async def test_confirm_card_in_a_chat_shares_one_feed_card_that_clears_on_click(
    db_session, db_engine
):
    """在会话里的确认卡：一个会话一张「待确认」（再出卡改写同一张），点开链接就删。"""
    from coreman.core import feishu_open

    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    card = {
        "schema": "2.0",
        "header": {"title": {"tag": "plain_text", "content": "确认：建任务群"}},
        "body": {
            "elements": [
                {
                    "tag": "button",
                    "behaviors": [
                        {
                            "type": "callback",
                            "value": {"event_key": "systems_write", "level": "confirm:s1"},
                        }
                    ],
                }
            ]
        },
        "task_id": "personal:1",
    }
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="confirm:chat",
            target={"chat_id": "oc_p2p", "user_id": "u1"},
            payload={"card": card},
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    feeds = [b for m, p, b in api.calls if "app_feed_card" in p]
    assert feeds, api.calls
    shown = json.dumps(feeds[0], ensure_ascii=False)
    assert feishu_open.chat_biz("oc_p2p") in shown
    assert "s=" in shown  # 链接带点开即删的签名


async def _long_done_item(
    factory, bot, *, group: bool, question: str = "你按这个来，行么？", task_id: int = 9
):
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="9:send:long_done",
            target={"chat_id": "oc_g1"},
            payload={
                "markdown": "✅ 回复已生成（耗时 133 秒），请查看上方内容。",
                "_long_done": {
                    "user": "u1",
                    "task_id": task_id,
                    "seconds": 133,
                    "group": group,
                    "question": question,
                },
            },
        )
        await session.commit()


class ChatAndMessage(FakeAPI):
    async def call(self, method, path, **kwargs):
        if path == "/open-apis/im/v1/chats/oc_g1":
            self.calls.append((method, path, {}))
            return {"data": {"name": "对接群"}}
        if method == "GET" and path == "/open-apis/im/v1/messages/om_r9":
            self.calls.append((method, path, {}))
            return {"data": {"items": [{"message_id": "om_r9", "message_position": "272"}]}}
        return await super().call(method, path, **kwargs)


async def _reply_card(factory, bot, task_id: int, mid: str) -> None:
    async with factory() as session:
        session.add(FeishuDelivery(task_id=task_id, bot_id=bot.id, message_id=mid))
        await session.commit()


async def test_group_long_task_done_turns_the_chat_card_into_a_notifying_done_card(
    db_session, db_engine
):
    """群聊完成提醒：这个群的卡片改成「已完成」并提醒，预览写问题，点开定位到回复；不发会话消息。"""
    bot, row, generation = await seed(db_session)
    # 这一轮的流早已推完：只留回复卡片的消息编号给定位用。
    await db_session.execute(
        sa_update(TaskStream)
        .where(TaskStream.task_id == row.task_id)
        .values(is_complete=True, finish_pushed_at=datetime.now(UTC))
    )
    await db_session.commit()
    factory, api = make_session_factory(db_engine), ChatAndMessage()
    await _reply_card(factory, bot, row.task_id, "om_r9")
    await _long_done_item(factory, bot, group=True, task_id=row.task_id)
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    [put] = [b for m, p, b in api.calls if m == "PUT" and p.endswith("app_feed_card/batch")]
    entry = put["feed_cards"][0]
    card = entry["app_feed_card"]
    assert card["biz_id"] == feishu_open.chat_biz("oc_g1") and entry["user_id"] == "u1"
    assert card["title"] == "AI 员工：回复已生成"
    assert card["status_label"] == {"text": "已完成", "type": "success"}
    assert card["preview"] == "「你按这个来，行么？」· 耗时 133 秒"
    assert "103" in entry["update_fields"]
    assert card["link"]["link"].startswith("http://localhost/api/feishu/open?chat=oc_g1&pos=272&b=")
    assert not [p for _, p, _ in api.calls if p == "/open-apis/im/v1/messages"]
    assert not [p for _, p, _ in api.calls if p.startswith("/open-apis/im/v1/chats/")]
    async with factory() as session:
        cleanup = await session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key == f"feed_ttl:{row.task_id}")
        )
        assert cleanup.payload == {
            "_feed_delete": {
                "biz": feishu_open.chat_biz("oc_g1"),
                "user": "u1",
                "task": row.task_id,
            }
        }
        assert cleanup.not_before > datetime.now(UTC) + timedelta(hours=23)
        cleanup.not_before = datetime.now(UTC)
        await session.commit()
    await transport.round()
    deleted = [b for m, p, b in api.calls if m == "DELETE"]
    assert deleted == [{"feed_cards": [{"biz_id": feishu_open.chat_biz("oc_g1"), "user_id": "u1"}]}]


async def test_done_card_without_question_shows_the_group_name(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), ChatAndMessage()
    await _long_done_item(factory, bot, group=True, question="")
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    [put] = [b for m, p, b in api.calls if m == "PUT" and p.endswith("app_feed_card/batch")]
    card = put["feed_cards"][0]["app_feed_card"]
    assert card["preview"] == "耗时 133 秒 · 对接群"
    # 没有回复卡片记录：不带位置，只进群。
    assert "&pos=" not in card["link"]["link"]


async def test_expired_card_is_kept_when_a_later_turn_took_it_over(db_session, db_engine):
    """到期清理时，这张卡片已经归之后的一轮：不删；还归这一轮就删。"""
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    biz = feishu_open.chat_biz("oc_g1")
    for task in (1, 2):
        async with factory() as session:
            await outbox.add(
                session,
                bot_id=bot.id,
                platform="feishu",
                kind="send",
                dedupe_key=f"feed_ttl:{task}",
                target={"user_id": "u1"},
                payload={"_feed_delete": {"biz": biz, "user": "u1", "task": task}},
            )
            await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    transport._feed_owner[(biz, "u1")] = 2
    await transport.round()
    deleted = [b for m, p, b in api.calls if m == "DELETE"]
    assert deleted == [{"feed_cards": [{"biz_id": biz, "user_id": "u1"}]}]  # 只有第 2 轮的
    assert (biz, "u1") not in transport._feed_owner


class DuplicateOnCreate(FakeAPI):
    """改写时卡片还不存在，新建时另一轮刚建好（reason 4）：再改写一次。"""

    async def call(self, method, path, **kwargs):
        if "app_feed_card" in path and method in ("PUT", "POST"):
            self.calls.append((method, path, kwargs.get("json") or {}))
            puts = [1 for m, p, _ in self.calls if m == "PUT" and "app_feed_card" in p]
            if method == "PUT" and len(puts) == 1:
                return {"data": {"failed_cards": [{"reason": 2}]}}
            if method == "POST":
                return {"data": {"failed_cards": [{"reason": 4}]}}
            return {"data": {}}
        return await super().call(method, path, **kwargs)


async def test_done_card_survives_a_concurrent_create(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), DuplicateOnCreate()
    await _long_done_item(factory, bot, group=True)
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    assert [m for m, p, _ in api.calls if "app_feed_card" in p] == ["PUT", "POST", "PUT"]
    assert not [p for _, p, _ in api.calls if p == "/open-apis/im/v1/messages"]


class FeedCardRefused(FakeAPI):
    """批量接口整体成功、逐张失败（无权限）。"""

    async def call(self, method, path, **kwargs):
        if "app_feed_card" in path:
            self.calls.append((method, path, kwargs.get("json") or {}))
            return {"data": {"failed_cards": [{"biz_id": "x", "user_id": "u1", "reason": 1}]}}
        return await super().call(method, path, **kwargs)


async def test_done_falls_back_to_a_chat_message_when_the_card_is_refused(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FeedCardRefused()
    await _long_done_item(factory, bot, group=True)
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    assert not [p for m, p, _ in api.calls if m == "POST" and p.endswith("app_feed_card")]
    [sent] = [b for _, p, b in api.calls if p == "/open-apis/im/v1/messages"]
    assert sent["receive_id"] == "oc_g1" and "133 秒" in sent["content"]
    async with factory() as session:
        assert not await session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key.like("feed_ttl:%"))
        )


async def test_private_done_relies_on_the_pin_and_falls_back_without_it(db_session, db_engine):
    """私聊：已经临时置顶就不再发；置顶没成功（没在置顶名单里）才发文字。"""
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    await _long_done_item(factory, bot, group=False)
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    transport._pinned.add("u1")
    await transport.round()
    assert not [p for _, p, _ in api.calls if p == "/open-apis/im/v1/messages"]
    assert not [p for _, p, _ in api.calls if "app_feed_card" in p]
    async with factory() as session:
        item = await session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key == "9:send:long_done")
        )
        item.status, item.dedupe_key = "pending", "10:send:long_done"
        await session.commit()
    transport._pinned.clear()
    await transport.round()
    [sent] = [b for _, p, b in api.calls if p == "/open-apis/im/v1/messages"]
    assert "133 秒" in sent["content"]


async def test_done_message_quotes_the_reply_card_of_its_own_round(db_session, db_engine):
    """完成提醒要发成会话消息时引用这一轮的回复卡片：下一轮已经开始，也不会落到它的卡片下面。"""
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    await _reply_card(factory, bot, row.task_id, "om_r9")
    await _long_done_item(factory, bot, group=False, task_id=row.task_id)
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    [sent] = [b for m, p, b in api.calls if m == "POST" and p.endswith("/messages/om_r9/reply")]
    assert sent["msg_type"] == "post" and "133 秒" in sent["content"]
    assert not [p for _, p, _ in api.calls if p == "/open-apis/im/v1/messages"]


class NoMediaCard(FakeAPI):
    async def call(self, method, path, **kwargs):
        if (kwargs.get("json") or {}).get("msg_type") == "interactive":
            self.calls.append((method, path, kwargs.get("json")))
            raise FeishuError(200860)
        return await super().call(method, path, **kwargs)


@pytest.mark.parametrize(
    ("api_class", "kinds"), [(FakeAPI, ["interactive"]), (NoMediaCard, ["interactive", "file"])]
)
async def test_reply_video_plays_in_its_own_card_or_falls_back_to_a_file(
    db_session, db_engine, api_class, kinds
):
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), api_class()
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="7:file:0",
            target={"chat_id": "oc1", "message_id": "om_q"},
            payload={
                "_file": {"file_key": "file_v3_v", "name": "demo.mp4", "size": 3, "media": "video"}
            },
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    target = f"/open-apis/im/v1/messages/{api_id('om_q')}/reply"
    sent = [b for _, p, b in api.calls if p == target]
    assert [b["msg_type"] for b in sent] == kinds
    card = json.loads(sent[0]["content"])
    assert card["config"]["enable_forward"] is False
    assert card["body"]["elements"][1]["file_key"] == "file_v3_v"


def test_feed_card_text_avoids_characters_feishu_shows_escaped():
    """飞书把消息流卡片文字按 HTML 转义后原样显示：「&&」会显示成「&amp;&amp;」。"""
    from coreman.runtime.gateway_feishu.feed import _clip

    assert _clip("⏳ 运行命令：cd /tmp && a <b>", 120) == "⏳ 运行命令：cd /tmp ＆＆ a ＜b＞"


async def test_background_panel_rides_on_the_final_card_and_refreshes_in_place(
    db_session, db_engine
):
    """进了后台阶段的一轮：终稿卡片带上后台区块，之后的出站条目整块替换区块并改标题。"""
    import uuid as _uuid

    from coreman.core.chat import background_runs
    from coreman.core.db.models import BackgroundRun
    from coreman.runtime.gateway_feishu.cards import BACKGROUND_PANEL_ID

    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    task = {"id": "a", "description": "订单导出", "kind": "agent", "status": "running"}
    run = BackgroundRun(
        bot_id=bot.id,
        session_key="oc1",
        relay_session_id=_uuid.uuid4(),
        origin_task_id=row.task_id,
        owner_platform_user_id="ou_1",
        platform="feishu",
        chat_id="oc1",
        chat_type="group",
        tasks=[task],
        deadline=datetime.now(UTC) + timedelta(hours=1),
        card_ref={"task_id": row.task_id},
    )
    db_session.add(run)
    await db_session.flush()
    await streams.update(
        db_session, row.task_id, activity={"background": background_runs.view(run)}
    )
    await streams.complete(
        db_session,
        row.task_id,
        final_text="已在后台开始 1 项",
        activity={"background": background_runs.view(run)},
    )
    await db_session.commit()
    await transport.round()
    [final] = [
        json.loads(body["card"]["data"])
        for method, path, body in api.calls
        if method == "PUT" and path == "/open-apis/cardkit/v1/cards/card1"
    ]
    panels = [e for e in final["body"]["elements"] if e.get("element_id") == BACKGROUND_PANEL_ID]
    assert len(panels) == 1
    assert "⏳ 已开工 · 后台 1 项进行中" in json.dumps(final, ensure_ascii=False)

    run.tasks = [{**task, "status": "completed"}]
    await background_runs.end(db_session, run, "finished")
    await background_runs.queue_card(db_session, run, "t1")
    await db_session.commit()
    await transport.round()
    [element] = [
        json.loads(body["element"])
        for method, path, body in api.calls
        if method == "PUT" and path.endswith(f"/elements/{BACKGROUND_PANEL_ID}")
    ]
    assert "全部完成" in element["header"]["title"]["content"]
    headings = [
        json.loads(body["partial_element"])["header"]["title"]["content"]
        for method, path, body in api.calls
        if method == "PATCH" and path.endswith("/elements/thinking_panel")
    ]
    assert headings[-1] == "✅ 后台全部完成"


async def test_platform_refusal_of_a_reply_is_logged_once_with_its_code(db_session, db_engine):
    # 飞书拒发令牌（21001）时回复发不出去：以前只记在投递行上、日志里什么都没有，
    # 没人知道为什么没回复。
    from structlog.testing import capture_logs

    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)

    class Refused(FakeAPI):
        async def call(self, method, path, **kwargs):
            if "/cardkit/" in path:
                raise FeishuError(21001)
            return await super().call(method, path, **kwargs)

    transport = FeishuTransport(
        factory, Refused(), bot_id=bot.id, instance_id="old", generation=generation
    )
    with capture_logs() as logs:
        await transport.round()
        async with factory() as session:
            await session.execute(
                sa_update(FeishuDelivery)
                .where(FeishuDelivery.task_id == row.task_id)
                .values(retry_at=None)
            )
            await session.commit()
        await transport.round()
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.failures == 2 and "21001" in delivery.last_error
    pushed = [e for e in logs if e["event"] == "feishu_push_failed"]
    assert len(pushed) == 1 and pushed[0]["code"] == 21001 and pushed[0]["task_id"] == row.task_id


async def test_final_outbox_platform_rejection_is_logged(db_session, db_engine):
    from structlog.testing import capture_logs

    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="notify",
            target={"chat_id": "oc1"},
            payload={"markdown": "notice"},
        )
        await session.commit()
    api.failure = 230013
    with capture_logs() as logs:
        await transport.consume_one()
    failed = [e for e in logs if e["event"] == "feishu_outbox_failed"]
    assert len(failed) == 1 and failed[0]["code"] == 230013


async def test_dispatcher_group_reply_hides_the_thinking(db_session, db_engine):
    """调度员在群里的回复：思考面板只留一句说明，没有思考内容和「查看完整思考过程」。"""
    from coreman.runtime.gateway_feishu.transport import HIDDEN_THINKING

    bot, row, generation = await seed(db_session)
    await db_session.execute(
        sa_update(TaskStream)
        .where(TaskStream.task_id == row.task_id)
        .values(
            reply_context={**row.reply_context, "_hide_thinking": True},
            session_url="https://example.com/session/1",
            thinking_md='🔧 wait_for {"wake_on":"any"}',
        )
    )
    await db_session.commit()
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    await streams.update(db_session, row.task_id, pending_text="进行中")
    await db_session.commit()
    await transport.round()
    await streams.complete(db_session, row.task_id, final_text="已派给员工")
    await db_session.commit()
    await transport.round()
    sent = json.dumps([b for _, _, b in api.calls], ensure_ascii=False)
    assert "wait_for" not in sent and "session_link" not in sent
    assert HIDDEN_THINKING in sent


class LimitedFeishu:
    """假飞书（HTTP 层）：`limited` 打开时，除发令牌外的每个请求都回限流。"""

    def __init__(self, status=429, code=99991400, headers=None):
        self.limited = True
        self.reply = (status, code, {"x-ogw-ratelimit-reset": "40"} if headers is None else headers)
        self.refused = 0
        self.requests = []

    def __call__(self, request):
        path = request.url.path
        if path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "test-token", "expire": 7200}
            )
        if self.limited:
            self.refused += 1
            status, code, headers = self.reply
            return httpx.Response(status, json={"code": code, "msg": "limit"}, headers=headers)
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.method, path, body))
        data = {"card_id": "card1", "message_id": "om_1", "reaction_id": "r1"}
        return httpx.Response(200, json={"code": 0, "data": data})

    def sent(self):
        return [
            body
            for method, path, body in self.requests
            if method == "POST" and (path.endswith("/reply") or path == "/open-apis/im/v1/messages")
        ]


@contextlib.asynccontextmanager
async def limited_transport(db_engine, bot, generation, server):
    async with httpx.AsyncClient(
        base_url="https://open.feishu.cn", transport=httpx.MockTransport(server)
    ) as http:
        yield FeishuTransport(
            make_session_factory(db_engine),
            FeishuClient("cli_test", "synthetic-secret", http=http),
            bot_id=bot.id,
            instance_id="old",
            generation=generation,
        )


async def add_notice(session, bot):
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key="notice",
        target={"chat_id": "oc1"},
        payload={"text": "任务做完了"},
    )
    await session.commit()


async def outbox_due(factory):
    """等待时间过去了：不真的等。返回之前还差多少秒到点。"""
    async with factory() as session:
        item = await session.scalar(select(OutboxItem))
        left = (item.not_before - datetime.now(UTC)).total_seconds()
        item.not_before = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
        return left


@pytest.mark.parametrize(
    "status,code,headers,wait",
    [
        (429, 99991400, {"x-ogw-ratelimit-reset": "40"}, 40),
        (400, 99991400, {"x-ogw-ratelimit-reset": "40"}, 40),
        (429, 0, {"Retry-After": "40"}, 40),
        (400, 230020, {}, 2),
        (200, 11232, {}, 2),
        (429, 99991400, {"x-ogw-ratelimit-reset": "86400"}, 600),
    ],
)
async def test_rate_limited_outbox_waits_and_is_sent_after_recovery(
    db_session, db_engine, status, code, headers, wait
):
    bot, row, generation = await seed(db_session)
    await streams.mark_finish_pushed(db_session, row.task_id)
    await add_notice(db_session, bot)
    factory = make_session_factory(db_engine)
    server = LimitedFeishu(status, code, headers)
    async with limited_transport(db_engine, bot, generation, server) as transport:
        for attempt in range(8):
            await transport.round()
            assert server.refused == attempt + 1
            async with factory() as session:
                item = await session.scalar(select(OutboxItem))
                assert (item.status, item.attempts) == ("pending", 0)
            if wait >= 40:
                # 没到飞书给的时间不再去试。
                await transport.round()
                assert server.refused == attempt + 1
            assert wait - 20 < await outbox_due(factory) <= wait + 20
        server.limited = False
        await transport.round()
    assert len(server.sent()) == 1 and "任务做完了" in server.sent()[0]["content"]
    async with factory() as session:
        item = await session.scalar(select(OutboxItem))
        assert (item.status, item.attempts) == ("sent", 0)


async def test_endless_rate_limit_gives_up_and_a_manual_retry_starts_over(db_session, db_engine):
    from structlog.testing import capture_logs

    bot, row, generation = await seed(db_session)
    await streams.mark_finish_pushed(db_session, row.task_id)
    await add_notice(db_session, bot)
    factory = make_session_factory(db_engine)
    server = LimitedFeishu()
    async with limited_transport(db_engine, bot, generation, server) as transport:
        await transport.round()
        await outbox_due(factory)
        async with factory() as session:
            item = await session.scalar(select(OutboxItem))
            since = item.payload[outbox.LIMITED_SINCE] - outbox.RATE_LIMIT_GIVE_UP.total_seconds()
            item.payload = {**item.payload, outbox.LIMITED_SINCE: since}
            await session.commit()
        with capture_logs() as logs:
            await transport.round()
        async with factory() as session:
            item = await session.scalar(select(OutboxItem))
            assert item.status == "failed"
            assert "99991400" in item.last_error and "持续限流" in item.last_error
            assert await outbox.retry(session, item.id)
            await session.commit()
        assert [e["code"] for e in logs if e["event"] == "feishu_outbox_failed"] == [99991400]
        # 人工重投后又被限流：重新开始等，不会马上判失败。
        await transport.round()
        async with factory() as session:
            assert (await session.scalar(select(OutboxItem))).status == "pending"


async def make_push_due(factory, task_id):
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, task_id)
        assert (delivery.failures, delivery.fallback) == (0, False)
        left = (delivery.retry_at - datetime.now(UTC)).total_seconds()
        delivery.retry_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
        return left


async def test_rate_limited_reply_finishes_on_its_own_card(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    server = LimitedFeishu()
    server.limited = False
    async with limited_transport(db_engine, bot, generation, server) as transport:
        await transport.round()
        async with factory() as session:
            await streams.complete(session, row.task_id, final_text="最终回答")
            await session.commit()
        server.limited = True
        for _ in range(8):
            await transport.round()
            assert 20 < await make_push_due(factory, row.task_id) <= 40
        server.limited = False
        await transport.round()
    cards = [
        body
        for method, path, body in server.requests
        if method == "PUT" and path == "/open-apis/cardkit/v1/cards/card1"
    ]
    assert len(cards) == 1 and "最终回答" in cards[0]["card"]["data"]
    assert len(server.sent()) == 1  # 只有最初那张卡，没有另发普通消息
    async with factory() as session:
        assert (await session.get(TaskStream, row.task_id)).finish_pushed_at is not None
        assert await session.scalar(select(OutboxItem)) is None


async def test_reply_card_limited_past_the_deadline_falls_back_to_a_message(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    server = LimitedFeishu()
    server.limited = False
    async with limited_transport(db_engine, bot, generation, server) as transport:
        await transport.round()
        async with factory() as session:
            await streams.complete(session, row.task_id, final_text="最终回答")
            await session.commit()
        server.limited = True
        await transport.round()
        await make_push_due(factory, row.task_id)
        async with factory() as session:
            delivery = await session.get(FeishuDelivery, row.task_id)
            since = delivery.layout[outbox.LIMITED_SINCE]
            since -= outbox.RATE_LIMIT_GIVE_UP.total_seconds()
            delivery.layout = {**delivery.layout, outbox.LIMITED_SINCE: since}
            await session.commit()
        await transport.round()
        server.limited = False
        await transport.round()
    assert any("最终回答" in body["content"] for body in server.sent())


async def test_a_new_rate_limit_after_a_successful_push_gets_its_own_deadline(
    db_session, db_engine
):
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    server = LimitedFeishu()
    async with limited_transport(db_engine, bot, generation, server) as transport:
        await transport.round()
        async with factory() as session:
            # 上一段限流发生在很久以前。
            delivery = await session.get(FeishuDelivery, row.task_id)
            delivery.layout = {**delivery.layout, outbox.LIMITED_SINCE: 1.0}
            await session.commit()
        server.limited = False
        await make_push_due(factory, row.task_id)
        await transport.round()
        async with factory() as session:
            await streams.complete(session, row.task_id, final_text="最终回答")
            await session.commit()
        server.limited = True
        await transport.round()
        await make_push_due(factory, row.task_id)  # 里面断言没有退成普通消息


async def _waiting_reminder(session, bot, kind):
    """给 u1 排一条群里的提醒：写操作确认卡（待确认），或任务平台的「等你处理」。"""
    if kind == "等你处理":
        target = {"chat_id": "oc_g1", "user_id": "u1"}
        meta = {"user": "u1", "message_id": "om_card", "question": "选哪个？", "code": "T-1"}
        payload = {"_pending_feed": meta}
    else:
        event = InboundEvent(
            bot_id=bot.id,
            platform="feishu",
            platform_msg_id="om_ask",
            kind="message",
            chat_type="group",
            chat_id="oc_g1",
            sender_platform_user_id="u1",
            payload={},
            reply_context={},
        )
        session.add(event)
        await session.flush()
        origin = await tasks.enqueue(
            session, NewTask(bot_id=bot.id, kind="chat", payload={}, inbound_event_id=event.id)
        )
        ref = f"personal:{origin.id}"
        value = {"task_id": ref, "event_key": "systems_write", "level": "confirm:s1"}
        button = {"tag": "button", "behaviors": [{"type": "callback", "value": value}]}
        target = {"chat_id": "oc_g1"}
        payload = {
            "card": {
                "schema": "2.0",
                "task_id": ref,
                "header": {"title": {"tag": "plain_text", "content": "确认修改备注"}},
                "body": {"elements": [button]},
            }
        }
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key="reminder",
        target=target,
        payload=payload,
    )
    await session.commit()


class FeedList(FakeAPI):
    """u1 消息列表里这个群的那张卡片：显示什么、响过几次；没建过、删掉了是 None。"""

    def __init__(self):
        super().__init__()
        self.card = None
        self.rings = 0

    async def call(self, method, path, **kwargs):
        result = await super().call(method, path, **kwargs)
        if "app_feed_card" not in path:
            return result
        body = kwargs["json"]
        if method == "DELETE":
            self.card = None
        elif method == "POST":
            self.card = dict(body["app_feed_card"])
            self.rings += not self.card["notify"]["close_notify"]
        elif self.card is None:
            return {"data": {"failed_cards": [{"reason": 2}]}}
        else:
            [entry] = body["feed_cards"]
            self.card.update(entry["app_feed_card"])
            self.rings += "103" in entry["update_fields"]
        return result

    @property
    def status(self):
        return self.card and self.card["status_label"]["text"]


async def _feed_end_due(factory, task_id):
    async with factory() as session:
        await session.execute(
            sa_update(OutboxItem)
            .where(OutboxItem.dedupe_key == f"feed_end:{task_id}")
            .values(not_before=datetime.now(UTC))
        )
        await session.commit()


@pytest.mark.parametrize("kind", ["待确认", "等你处理"])
@pytest.mark.parametrize("done_notice", [False, True])
async def test_waiting_card_outlives_the_turn_that_raised_it(
    db_session, db_engine, kind, done_notice
):
    """等人处理的提醒不受引出它的那一轮收尾影响；那一轮做完了照样响一声。"""
    bot, row, generation = await seed(db_session)
    await _long_running(db_session, row, "group")
    factory, api = make_session_factory(db_engine), FeedList()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    assert api.status == "进行中"
    await _waiting_reminder(db_session, bot, kind)
    await transport.round()
    assert api.status == kind
    waiting, rings = dict(api.card), api.rings
    # 这一轮还在动：最后动作变了，不能写进等人处理的那张卡片。
    await streams.update(
        db_session,
        row.task_id,
        activity={"at": liveness.iso(datetime.now(UTC)), "label": "运行命令：跑测试"},
    )
    await db_session.commit()
    await transport.round()
    assert api.card == waiting
    await streams.complete(db_session, row.task_id, final_text="请先确认")
    await db_session.commit()
    if done_notice:
        await _long_done_item(factory, bot, group=True, task_id=row.task_id)
    await transport.round()
    await _feed_end_due(factory, row.task_id)
    await transport.round()
    assert api.card == waiting
    assert api.rings == rings + done_notice
    assert not [b for b in api.calls if "请查看上方内容" in json.dumps(b, ensure_ascii=False)]


async def test_a_later_long_turn_does_not_replace_the_waiting_card(db_session, db_engine):
    """提醒还没处理，同一群里又一轮跑满 1 分钟：提醒留着；处理完了才轮到「进行中」。"""
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FeedList()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await _waiting_reminder(db_session, bot, "待确认")
    await transport.round()
    await _long_running(db_session, row, "group")
    await transport.round()
    assert api.status == "待确认"
    async with factory() as session:
        sent = await session.scalar(select(OutboxItem).where(OutboxItem.dedupe_key == "reminder"))
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="card_update",
            dedupe_key="reminder:done",
            target={"message_id": sent.payload["_feishu_message_id"]},
            payload={"card": {"schema": "2.0", "body": {"elements": []}}},
        )
        await session.commit()
    await transport.round()
    await transport.round()
    assert api.status == "进行中"


async def test_done_card_is_made_when_the_waiting_card_is_already_gone(db_session, db_engine):
    """提醒在飞书那边已经不在了：完成提醒照常建一张「已完成」。"""
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FeedList()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await _waiting_reminder(db_session, bot, "待确认")
    await transport.round()
    api.card = None
    await _long_done_item(factory, bot, group=True, task_id=row.task_id)
    await transport.round()
    assert api.status == "已完成"


class LostReply(FakeAPI):
    """第一条消息已经送达，应答却没收到。"""

    async def call(self, method, path, **kwargs):
        result = await super().call(method, path, **kwargs)
        if "uuid" in (kwargs.get("json") or {}) and not getattr(self, "lost", False):
            self.lost = True
            raise FeishuError(-1, "transport or response failure")
        return result


async def _retry_now(factory, key):
    async with factory() as session:
        item = await session.scalar(select(OutboxItem).where(OutboxItem.dedupe_key == key))
        assert item.status == "pending"
        item.not_before = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()


async def test_done_notice_is_not_repeated_after_a_lost_reply(db_session, db_engine):
    """完成提醒其实已经发到：重试用同一个 uuid，不另发一条同样意思的。"""
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), LostReply()
    await _reply_card(factory, bot, row.task_id, "om_r9")
    await _long_done_item(factory, bot, group=False, task_id=row.task_id)
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.consume_one()
    await _retry_now(factory, "9:send:long_done")
    await transport.consume_one()
    assert len(api.messages) == 1
    async with factory() as session:
        item = await session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key == "9:send:long_done")
        )
        assert item.status == "sent"


async def test_new_session_divider_is_not_repeated_after_a_lost_reply(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), LostReply()
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="new-session:1",
            target={"chat_id": "oc1"},
            payload={"_new_session": {"single": True, "label": "新会话"}, "text": "会话已重置"},
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.consume_one()
    await _retry_now(factory, "new-session:1")
    await transport.consume_one()
    assert len(api.messages) == 1
