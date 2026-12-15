"""飞书「收到即打」：消息一入队就在原消息上打「处理中」表情，不等 worker 开流。

守的是整条生命周期：入队即打；开流后接着用同一个表情（不打第二个），照旧在回复送达时撤掉；
没等到回复任务就结束的（被合并、取消、排队过期、开流前失败）也撤掉；打不上不影响入队和回复。
网关换了进程（重启、交接）也一样，所以用例里打表情和后续处理用的是两个 transport。
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from coreman.core.bus import instances, leases, streams, tasks
from coreman.core.db.models import (
    Bot,
    FeishuDelivery,
    InboundEvent,
    OutboxItem,
    Task,
    TaskStream,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuError
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_feishu.reply_buttons import admit
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from tests.integration.test_feishu_transport import FakeAPI

pytestmark = pytest.mark.usefixtures("runtime_settings")

CHAT = "oc_chat"
MID = "om_question"


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch):
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


class ReactionAPI(FakeAPI):
    """记下表情接口的调用；`reject` 里的方法（POST / DELETE）一律报错。"""

    def __init__(self, reject=()):
        super().__init__()
        self.reject = set(reject)
        self.added = 0

    async def call(self, method, path, **kwargs):
        if "/reactions" not in path:
            return await super().call(method, path, **kwargs)
        self.calls.append((method, path, kwargs.get("json") or {}))
        if method in self.reject:
            raise FeishuError(231003)
        if method == "POST":
            self.added += 1
            return {"data": {"reaction_id": f"reaction{self.added}"}}
        return {"data": {}}


def _added(api, mid=MID):
    return [p for m, p, _ in api.calls if m == "POST" and p.endswith(f"/{mid}/reactions")]


def _removed(api, mid=MID):
    return [p for m, p, _ in api.calls if m == "DELETE" and f"/{mid}/reactions/" in p]


async def _bot(session) -> tuple[Bot, int]:
    """一个飞书机器人，租约在网关实例 `gw` 名下；还没有任何任务和流。"""
    user = User(display_name="test")
    session.add(user)
    await session.flush()
    bot = Bot(
        bot_key="demo-bot",
        platform="feishu",
        name="demo-bot",
        created_by=user.id,
        model="vllm/test",
        working_dir="/d",
        credentials_enc="unused",
    )
    session.add(bot)
    await session.flush()
    await instances.register(
        session, instance_id="gw", service="gateway-feishu", version="test", capacity=None
    )
    await leases.ensure_rows(session, "feishu")
    lease = await leases.acquire(session, bot_id=bot.id, platform="feishu", instance_id="gw")
    await session.commit()
    return bot, lease.generation


def _message(bot, mid=MID, *, chat_type="single", mentions_bot=False, text="帮我查一下昨天的退款"):
    return InboundMessage(
        platform="feishu",
        bot_id=bot.id,
        kind="message",
        chat_type=chat_type,
        chat_id=CHAT,
        sender={"platform_user_id": "employee", "open_id": "ou_employee"},
        message_id=mid,
        mentions_bot=mentions_bot,
        parts=[{"type": "text", "text": text}],
        reply_context={"chat_id": CHAT, "chat_type": chat_type, "message_id": mid},
    )


async def _receive(factory, bot, message, **snapshot) -> Task | None:
    """网关在应答窗口里做的事：入站落库、入队、提交。返回这条消息排上的任务（没排上为 None）。"""
    info = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None, **snapshot)
    async with factory() as session:
        await admit(session, info, message, lease_generation=1)
        await session.commit()
        return await session.scalar(
            select(Task)
            .join(InboundEvent, InboundEvent.id == Task.inbound_event_id)
            .where(
                InboundEvent.bot_id == bot.id, InboundEvent.platform_msg_id == message.message_id
            )
        )


def _transport(factory, api, bot, generation) -> FeishuTransport:
    return FeishuTransport(factory, api, bot_id=bot.id, instance_id="gw", generation=generation)


async def _later(factory, transport, rounds=2) -> None:
    """过了一会儿：推迟的出站条目都到点了，网关又跑了几轮。"""
    for _ in range(rounds):
        async with factory() as session:
            await session.execute(
                update(OutboxItem)
                .where(OutboxItem.status == "pending")
                .values(not_before=datetime.now(UTC) - timedelta(seconds=1))
            )
            await session.commit()
        await transport.round()


async def _open_stream(factory, bot, task, generation, *, chat_type="single") -> None:
    """worker 开流：先只有思考，还没有正文。"""
    async with factory() as session:
        await streams.create(
            session,
            task_id=task.id,
            bot_id=bot.id,
            platform="feishu",
            stream_id=f"s{task.id}",
            reply_context={"chat_id": CHAT, "chat_type": chat_type, "message_id": MID},
            lease_generation=generation,
            running_since=datetime.now(UTC),
        )
        await streams.update(session, task.id, thinking_md="working")
        await session.commit()


async def _unsettled_outbox(factory) -> list[str]:
    async with factory() as session:
        return list(
            await session.scalars(
                select(OutboxItem.status).where(OutboxItem.status.not_in(("sent", "skipped")))
            )
        )


@pytest.mark.parametrize(
    ("chat_type", "mentions_bot"),
    [("single", False), ("group", True)],
    ids=["private_message", "group_mention"],
)
async def test_message_gets_the_emoji_as_soon_as_it_is_queued(
    db_session, db_engine, chat_type, mentions_bot
):
    bot, generation = await _bot(db_session)
    factory, api = make_session_factory(db_engine), ReactionAPI()
    message = _message(bot, chat_type=chat_type, mentions_bot=mentions_bot)
    task = await _receive(factory, bot, message)
    await _transport(factory, api, bot, generation).round()
    # 任务还在排队、没有流，原消息上已经有「处理中」表情。
    assert task is not None and task.status == "queued"
    assert len(_added(api)) == 1 and api.calls[0][2] == {"reaction_type": {"emoji_type": "Typing"}}
    async with factory() as session:
        assert await session.get(TaskStream, task.id) is None
    # 排队期间表情一直留着，也不会再打一个。
    await _later(factory, _transport(factory, api, bot, generation))
    assert len(_added(api)) == 1 and not _removed(api)


async def test_group_message_without_mention_gets_no_emoji(db_session, db_engine):
    bot, generation = await _bot(db_session)
    bot.group_observe = "on"
    await db_session.commit()
    factory, api = make_session_factory(db_engine), ReactionAPI()
    # 开着旁听：没 @ 的群消息只记账、排一个延后的判断，不建对话任务。
    observed = await _receive(
        factory, bot, _message(bot, "om_chatter", chat_type="group"), observe=True
    )
    assert observed is None or observed.kind == "group_observe"
    # 即便排上了对话任务（没开旁听的快照不拦），没 @ 的群消息也不打。
    queued = await _receive(factory, bot, _message(bot, "om_aside", chat_type="group"))
    assert queued is not None and queued.kind == "chat"
    transport = _transport(factory, api, bot, generation)
    await transport.round()
    await _later(factory, transport)
    assert api.calls == []


async def test_stream_takes_over_the_emoji_and_removes_it_with_the_answer(db_session, db_engine):
    bot, generation = await _bot(db_session)
    factory, api = make_session_factory(db_engine), ReactionAPI()
    task = await _receive(factory, bot, _message(bot))
    await _transport(factory, api, bot, generation).round()
    assert len(_added(api)) == 1
    # 网关换了进程之后 worker 才开流：接着用收到时打的那个，不打第二个。
    transport = _transport(factory, api, bot, generation)
    await _open_stream(factory, bot, task, generation)
    await _later(factory, transport)
    assert len(_added(api)) == 1 and not _removed(api)
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, task.id)
        assert delivery.reaction_id == "reaction1" and not delivery.reaction_done
    async with factory() as session:
        await streams.complete(session, task.id, final_text="昨天退款 12 笔")
        await tasks.finish(session, task.id, status="succeeded")
        await session.commit()
    await _later(factory, transport)
    # 回复送达：撤掉的就是收到时打的那个，只撤一次；队列里也没有留着等的条目。
    assert _removed(api) == [f"/open-apis/im/v1/messages/{MID}/reactions/reaction1"]
    assert len(_added(api)) == 1
    assert any("昨天退款 12 笔" in str(body) for _, _, body in api.calls)
    assert await _unsettled_outbox(factory) == []


async def test_stream_opened_before_the_emoji_was_added_gets_only_one(db_session, db_engine):
    bot, generation = await _bot(db_session)
    factory, api = make_session_factory(db_engine), ReactionAPI()
    task = await _receive(factory, bot, _message(bot))
    # 网关这一轮还没跑，worker 已经开流：这一轮只打一个表情。
    await _open_stream(factory, bot, task, generation)
    transport = _transport(factory, api, bot, generation)
    await transport.round()
    await _later(factory, transport)
    assert len(_added(api)) == 1 and not _removed(api)
    async with factory() as session:
        await streams.complete(session, task.id, final_text="done")
        await tasks.finish(session, task.id, status="succeeded")
        await session.commit()
    await _later(factory, transport)
    assert len(_added(api)) == 1 and len(_removed(api)) == 1
    assert await _unsettled_outbox(factory) == []


@pytest.mark.parametrize(
    ("status", "error_code"),
    [
        ("cancelled", "merged"),
        ("cancelled", "stale_expired"),
        ("cancelled", "cancelled"),
        ("failed", "session_busy"),
    ],
)
async def test_emoji_is_removed_when_the_task_ends_without_a_reply(
    db_session, db_engine, status, error_code
):
    bot, generation = await _bot(db_session)
    factory, api = make_session_factory(db_engine), ReactionAPI()
    task = await _receive(factory, bot, _message(bot))
    await _transport(factory, api, bot, generation).round()
    assert len(_added(api)) == 1
    # 没开流任务就结束了（并进别的轮次、排队过期没人选、被取消、开流前失败）。
    async with factory() as session:
        await tasks.finish(session, task.id, status=status, error_code=error_code)
        await session.commit()
    transport = _transport(factory, api, bot, generation)
    await _later(factory, transport)
    assert _removed(api) == [f"/open-apis/im/v1/messages/{MID}/reactions/reaction1"]
    await _later(factory, transport)
    assert len(_added(api)) == 1 and len(_removed(api)) == 1
    assert await _unsettled_outbox(factory) == []


async def test_failing_to_add_the_emoji_does_not_touch_the_queued_message(db_session, db_engine):
    bot, generation = await _bot(db_session)
    factory, api = make_session_factory(db_engine), ReactionAPI(reject={"POST"})
    task = await _receive(factory, bot, _message(bot))
    transport = _transport(factory, api, bot, generation)
    await transport.round()
    await _later(factory, transport)
    # 表情接口报错（没权限、消息已撤回）：只试一次，不算出站失败，任务照旧排着。
    assert len(_added(api)) == 1 and await _unsettled_outbox(factory) == []
    async with factory() as session:
        assert (await session.get(Task, task.id)).status == "queued"
    # 之后照常开流、回复。
    await _open_stream(factory, bot, task, generation)
    async with factory() as session:
        await streams.complete(session, task.id, final_text="answer")
        await tasks.finish(session, task.id, status="succeeded")
        await session.commit()
    await _later(factory, transport)
    assert any("answer" in str(body) for _, path, body in api.calls if "/reactions" not in path)
    async with factory() as session:
        assert (await session.get(TaskStream, task.id)).finish_pushed_at is not None


async def test_emoji_that_cannot_be_removed_is_retried_without_failing_delivery(
    db_session, db_engine
):
    bot, generation = await _bot(db_session)
    factory, api = make_session_factory(db_engine), ReactionAPI()
    task = await _receive(factory, bot, _message(bot))
    transport = _transport(factory, api, bot, generation)
    await transport.round()
    async with factory() as session:
        await tasks.finish(session, task.id, status="cancelled", error_code="cancelled")
        await session.commit()
    api.reject = {"DELETE"}
    await _later(factory, transport, rounds=1)
    # 撤不掉：留着稍后再试，不记成出站失败。
    assert len(_removed(api)) == 1 and await _unsettled_outbox(factory) == ["pending"]
    api.reject = set()
    await _later(factory, transport)
    assert len(_removed(api)) == 2 and await _unsettled_outbox(factory) == []
    # 一直撤不掉（消息已被撤回）：试几次就算了，不会没完没了地留在队列里。
    other = await _receive(factory, bot, _message(bot, "om_recalled"))
    await transport.round()
    async with factory() as session:
        await tasks.finish(session, other.id, status="cancelled", error_code="cancelled")
        await session.commit()
    api.reject = {"DELETE"}
    await _later(factory, transport, rounds=12)
    assert 1 < len(_removed(api, "om_recalled")) < 12
    assert await _unsettled_outbox(factory) == []


async def test_commands_and_redelivered_events_add_no_extra_emoji(db_session, db_engine):
    bot, generation = await _bot(db_session)
    factory, api = make_session_factory(db_engine), ReactionAPI()
    # 重置、停止走快车道，马上有回执：不打。
    command = await _receive(factory, bot, _message(bot, "om_command", text="/new"))
    assert command is not None and command.kind == "command"
    # 平台重推同一条消息：只打一个。
    await _receive(factory, bot, _message(bot))
    await _receive(factory, bot, _message(bot))
    transport = _transport(factory, api, bot, generation)
    await transport.round()
    await _later(factory, transport)
    assert len(_added(api)) == 1 and not _added(api, "om_command")


@pytest.mark.usefixtures("assistant_master")
async def test_personal_assistant_gets_no_emoji_on_receipt(db_session, db_engine):
    from tests.integration.assistant_helpers import seed_assistant

    bot, _ = await seed_assistant(db_session)
    factory = make_session_factory(db_engine)
    task = await _receive(factory, bot, _message(bot))
    # 个人助理不打「打字中」：消息照常入队，但不排表情。
    assert task is not None
    async with factory() as session:
        assert not list(await session.scalars(select(OutboxItem)))
