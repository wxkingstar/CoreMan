"""AI 员工互相求助半路出事：对方没做完、消息没送到、权限变了、节点离线，都要当场收住并说清楚。"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import bot_collaboration as service
from coreman.core.chat import collaboration_setup as setup_service
from coreman.core.chat import human_collaboration as human
from coreman.core.chat.collaboration_tools import invoke
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Announcement,
    Bot,
    BotAllowedUser,
    BotCollaboration,
    BotCollaborationRoute,
    BotHumanPartner,
    HumanCollaboration,
    InboundEvent,
    OutboxItem,
    RelayServer,
    RuntimeNode,
    Task,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuError
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from coreman.runtime.worker.commands import do_stop
from tests.integration.test_bot_collaboration import receipt, setup
from tests.integration.test_collaboration_tools import fresh
from tests.integration.test_human_collaboration import setup as setup_colleague
from tests.integration.worker_helpers import MASTER, build_ctx

CIPHER = Cipher(MASTER)


class Client:
    """假的飞书：每个机器人都在群里，各有自己的身份。"""

    def __init__(self, app_id: str, secret: str) -> None:
        self.app_id = app_id

    async def get_token(self) -> str:
        return "t"

    async def call(self, method: str, path: str, **_: object) -> dict:
        if path.endswith("/info/"):
            return await self.identity()
        assert path.endswith("/is_in_chat")
        return {"data": {"is_in_chat": True}}

    async def identity(self) -> dict:
        return {"bot": {"open_id": f"open-{self.app_id}"}}

    async def aclose(self) -> None:
        pass


async def ready_pair(session, monkeypatch, client=Client):
    """两位员工各有自己的应用和在线的节点；提问人刚在群里交代了一件要求助的事。"""
    a, b, actor, _, task = await fresh(session)
    relay = await session.get(RelayServer, a.relay_server_id)
    first = await session.get(RuntimeNode, relay.runtime_node_id)
    second = RuntimeNode(
        id=uuid.uuid4(),
        name="node-2",
        token_hash="other-token-hash",
        workspace_root="/data",
        hostname="helper.test",
        username="coreman",
        platform="linux",
        architecture="amd64",
        environment="host",
        version="test",
    )
    session.add(second)
    await session.flush()
    other = RelayServer(
        runtime_node_id=second.id,
        name="r2",
        host="helper.test",
        clawrelay_port=80,
        model_provider="claude",
    )
    session.add(other)
    await session.flush()
    b.relay_server_id = other.id
    first.heartbeat_at = second.heartbeat_at = datetime.now(UTC)
    for bot, app in ((a, "app-a"), (b, "app-b")):
        bot.credentials_enc = encrypt_json(
            CIPHER, {"app_id": app, "app_secret": "test"}, CREDENTIALS_AAD
        )
    await session.commit()
    monkeypatch.setattr(setup_service, "FeishuClient", client)
    return a, b, actor, task, (first, second)


async def ask(session, task, actor, key="helper"):
    value = await invoke(
        session,
        task_id=task.id,
        actor=str(actor.id),
        name="request_collaboration",
        arguments={"collaborator_id": key, "question": "核实当前库存"},
        cipher=CIPHER,
    )
    await session.commit()
    return value


async def ledger(session, task) -> BotCollaboration | None:
    return await session.scalar(
        select(BotCollaboration).where(BotCollaboration.source_task_id == task.id)
    )


async def probes(session) -> list[OutboxItem]:
    rows = await session.scalars(
        select(OutboxItem)
        .where(OutboxItem.payload.has_key("_collaboration_setup_id"))
        .order_by(OutboxItem.id)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def registered(session, monkeypatch):
    """第一次求助：已登记，两条核验消息排着还没发出去。"""
    a, b, actor, task, nodes = await ready_pair(session, monkeypatch)
    assert (await ask(session, task, actor))["status"] == "waiting_identity"
    row = await ledger(session, task)
    route = await session.get(BotCollaborationRoute, row.route_id)
    assert [p.status for p in await probes(session)] == ["pending", "pending"]
    return a, b, actor, task, row, route


async def closing_notices(session, row) -> list[OutboxItem]:
    rows = await session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"collaboration:{row.id}:closed")
    )
    return list(rows)


async def told_in_group(session, a, task, row, reason: str) -> None:
    """发起求助的员工在原消息下面说一次：为什么停了、没有完整结论。"""
    [notice] = await closing_notices(session, row)
    origin = await session.get(InboundEvent, task.inbound_event_id)
    assert notice.bot_id == a.id and notice.status == "pending"
    assert notice.target == {"chat_id": "group", "message_id": origin.platform_msg_id}
    assert reason in notice.payload["text"] and "不能给出完成结论" in notice.payload["text"]


# ---- 对方没做完、消息没送到 -----------------------------------------------------------


async def delivered(session, item_id, mid) -> None:
    item = await session.get(OutboxItem, item_id)
    item.status, item.payload = "sent", {**item.payload, "_feishu_message_id": mid}


async def working(session, phase):
    """推进到对方正在做（helper），或发起方正在汇总反馈（resume）。"""
    a, b, _, route, task, row = await setup(session)
    await service.send_message(session, row, route)
    await delivered(session, row.request_outbox_id, "request")
    await receipt(session, b, mid="request", union="ua")
    await service.tick(session, datetime.now(UTC))
    if phase == "resume":
        row.response = "库存 73"
        await service.send_message(session, row, route, response=True)
        await delivered(session, row.response_outbox_id, "reply")
        await receipt(session, a, mid="reply", union="ub", parent="request")
        await service.tick(session, datetime.now(UTC))
    await session.commit()
    assert row.status == ("helper_running" if phase == "helper" else "resuming")
    return a, task, row, row.helper_task_id if phase == "helper" else row.resume_task_id


@pytest.mark.parametrize(
    ("phase", "ending"),
    [("helper", "failed"), ("helper", "cancelled"), ("helper", "timed_out"), ("resume", "failed")],
)
async def test_help_ends_when_the_working_turn_died(db_session, phase, ending):
    """那一轮的进程没了，没人替它收尾：看护当场关单告诉提问人，不用等满半小时。"""
    a, task, row, turn_id = await working(db_session, phase)
    # 还在做：什么都不动。
    await service.tick(db_session, datetime.now(UTC))
    assert row.status in ("helper_running", "resuming")
    assert await closing_notices(db_session, row) == []

    await tasks.finish(db_session, turn_id, status=ending)
    await db_session.commit()
    assert await service.tick(db_session, datetime.now(UTC)) == 0
    assert (row.status, row.error) == ("failed", "协作任务中断")
    await told_in_group(db_session, a, task, row, "协作任务中断")
    # 已经关了的不再说第二遍。
    await service.tick(db_session, datetime.now(UTC))
    assert len(await closing_notices(db_session, row)) == 1


@pytest.mark.parametrize("leg", ["ask", "reply"])
@pytest.mark.parametrize("ending", ["failed", "skipped"])
async def test_help_ends_when_its_message_was_never_delivered(db_session, leg, ending):
    a, _, _, route, task, row = await setup(db_session)
    await service.send_message(db_session, row, route)
    if leg == "reply":
        await delivered(db_session, row.request_outbox_id, "request")
        row.response = "库存 73"
        await service.send_message(db_session, row, route, response=True)
    waiting = "waiting_helper" if leg == "ask" else "waiting_source"
    await db_session.commit()
    # 还在排队发：接着等。
    await service.tick(db_session, datetime.now(UTC))
    assert row.status == waiting

    item_id = row.request_outbox_id if leg == "ask" else row.response_outbox_id
    item = await db_session.get(OutboxItem, item_id)
    item.status = ending
    await db_session.commit()
    await service.tick(db_session, datetime.now(UTC))
    assert (row.status, row.error) == ("failed", "协作消息投递失败")
    await told_in_group(db_session, a, task, row, "协作消息投递失败")


@pytest.mark.parametrize("ending", ["failed", "timed_out"])
async def test_a_question_is_not_sent_for_a_turn_that_died_after_asking(
    db_session, monkeypatch, ending
):
    a, _, _, task, row, _ = await registered(db_session, monkeypatch)
    await service.tick(db_session, datetime.now(UTC))
    assert row.status == "waiting_identity"
    await tasks.finish(db_session, task.id, status=ending)
    await db_session.commit()
    await service.tick(db_session, datetime.now(UTC))
    assert (row.status, row.request_outbox_id) == ("failed", None)
    await told_in_group(db_session, a, task, row, "协作任务中断")


# ---- 叫停与公告 -------------------------------------------------------------------------


async def test_stopping_withdraws_the_identity_checks_not_sent_yet(
    db_engine, db_session, monkeypatch
):
    """叫停之后，群里不能再冒出两个机器人互相 @ 的核验消息。"""
    a, b, actor, task, row, route = await registered(db_session, monkeypatch)
    await do_stop(db_session, build_ctx(db_engine, task), a.id, "group", "human-id")
    await db_session.commit()
    assert row.status == "cancelled"
    checks = await probes(db_session)
    assert {p.bot_id for p in checks} == {a.id, b.id}
    assert [p.status for p in checks] == ["skipped", "skipped"]
    assert (await setup_service.status(db_session, route))["status"] == "failed"

    # 下一轮再求助：重新核验，不接着等那两条已经撤回的。
    await tasks.finish(db_session, task.id, status="cancelled")
    again = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=a.id,
            kind="chat",
            session_key="group",
            inbound_event_id=task.inbound_event_id,
        ),
    )
    again.status = "running"
    await db_session.commit()
    assert (await ask(db_session, again, actor))["status"] == "waiting_identity"
    assert [p.status for p in await probes(db_session)] == ["skipped"] * 2 + ["pending"] * 2


async def test_talking_during_an_announcement_leaves_the_help_alone(db_session):
    """公告期间说话只会收到公告、不会开新的一轮：进行中的求助不该被它顶掉。"""
    a, _, _, _, task, row = await setup(db_session)
    notice = Announcement(scope="bot", bot_id=a.id, content="维护中")
    db_session.add(notice)
    await db_session.commit()

    async def say(mid: str) -> None:
        message = InboundMessage(
            platform="feishu",
            bot_id=a.id,
            kind="message",
            chat_type="group",
            chat_id="group",
            sender={"platform_user_id": "human-id"},
            message_id=mid,
            mentions_bot=True,
            parts=[{"type": "text", "text": "再看一下退货单"}],
            reply_context={"chat_id": "group", "message_id": mid},
        )
        snapshot = SimpleNamespace(id=a.id, bot_key=a.bot_key, welcome_message=None)
        assert await enqueue_inbound(db_session, snapshot, message, lease_generation=1)
        await db_session.commit()

    await say("during")
    await db_session.refresh(task)
    assert row.status == "requested" and task.cancel_requested_at is None
    assert await closing_notices(db_session, row) == []
    # 公告撤了之后再说话：照旧由新的一轮接管。
    notice.is_active = False
    await db_session.commit()
    await say("after")
    assert row.status == "cancelled"


# ---- 登记时、核验途中 -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("side", "trouble"),
    [("asker", "offline"), ("helper", "offline"), ("helper", "draining"), ("helper", "disabled")],
)
async def test_help_is_refused_at_once_while_a_runtime_is_unavailable(
    db_session, monkeypatch, side, trouble
):
    _, _, actor, task, nodes = await ready_pair(db_session, monkeypatch)
    node = nodes[0] if side == "asker" else nodes[1]
    if trouble == "offline":
        node.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
    elif trouble == "draining":
        node.draining = True
    else:
        node.is_active = False
    await db_session.commit()
    refused = await ask(db_session, task, actor)
    assert refused["stop"] is True and refused.get("error") == "协作伙伴运行时不可用，本轮已停止"
    # 节点回来了，这一轮也不再试：答复里已经说了停止。
    node.heartbeat_at, node.draining, node.is_active = datetime.now(UTC), False, True
    await db_session.commit()
    assert (await ask(db_session, task, actor))["error"] == refused["error"]
    assert await ledger(db_session, task) is None and await probes(db_session) == []


async def _never() -> dict:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


@pytest.mark.parametrize(
    ("trouble", "reason"),
    [
        ("refused", "暂时无法验证协作机器人身份"),
        ("no_answer", "暂时无法验证协作机器人身份"),
        ("same_identity", "身份不能相同"),
    ],
)
async def test_help_is_refused_when_the_employees_cannot_be_told_apart(
    db_session, monkeypatch, trouble, reason
):
    class Troubled(Client):
        async def identity(self) -> dict:
            if trouble == "refused":
                raise FeishuError(99991672)
            return {"bot": {"open_id": "same"}} if trouble == "same_identity" else await _never()

    _, _, actor, task, _ = await ready_pair(db_session, monkeypatch, Troubled)
    # 时限照用产品代码自己设的那个，只把等待缩短。
    real = asyncio.timeout
    monkeypatch.setattr(asyncio, "timeout", lambda limit: real(limit and limit / 500))
    refused = await asyncio.wait_for(ask(db_session, task, actor), 5)
    assert refused["stop"] is True and reason in refused.get("error", "")
    assert await ledger(db_session, task) is None and await probes(db_session) == []


@pytest.mark.parametrize("revoked", ["help_closed", "asker_list", "helper_list", "person"])
async def test_a_permission_withdrawn_midway_stops_the_identity_check(
    db_engine, db_session, monkeypatch, revoked
):
    a, b, actor, _, _, route = await registered(db_session, monkeypatch)
    assert (await setup_service.status(db_session, route))["status"] == "pending"
    if revoked == "help_closed":
        b.accept_bot_help = False
    elif revoked == "person":
        actor.status = "disabled"
    else:
        bot = a if revoked == "asker_list" else b
        db_session.add(BotAllowedUser(bot_id=bot.id, user_id=a.created_by))
    await db_session.commit()

    transport = FeishuTransport(
        make_session_factory(db_engine), None, bot_id=a.id, instance_id="test", generation=1
    )

    async def unexpected_send(item):
        pytest.fail("nothing may be sent after the permission is gone")

    monkeypatch.setattr(transport, "_send_item", unexpected_send)
    assert await transport.consume_one()
    assert (await probes(db_session))[0].status == "skipped"
    state = await setup_service.status(db_session, route)
    assert (state["status"], state["reason"]) == ("failed", "permission_revoked")


@pytest.mark.parametrize("side", [0, 1])
@pytest.mark.parametrize("ending", ["failed", "skipped"])
async def test_an_identity_check_that_was_not_delivered_ends_the_help_now(
    db_session, monkeypatch, side, ending
):
    """核验消息发不出去就不会有结果：马上停下并说明，不白等到过期。"""
    a, _, _, task, row, route = await registered(db_session, monkeypatch)
    sent, lost = (await probes(db_session))[:: 1 if side else -1]
    await delivered(db_session, sent.id, "probe")
    lost.status = ending
    await db_session.commit()
    if side:
        # 按先后核对：前一条要等到对方那边收到，才轮到看后一条。
        await _seen_by_helper(db_session, route, sent)
    await service.tick(db_session, datetime.now(UTC))
    assert route.setup["status"] == "failed"
    assert route.setup["reason"] == "probe_delivery_failed"
    assert row.status == "cancelled"
    await told_in_group(db_session, a, task, row, "协作消息身份暂时无法验证")


async def _seen_by_helper(session, route, item) -> None:
    raw = {
        "header": {
            "app_id": "app-b",
            "tenant_key": "tenant",
            "event_type": "im.message.receive_v1",
        },
        "event": {
            "sender": {"sender_type": "bot", "sender_id": {"union_id": "union-a"}},
            "message": {
                "message_id": "probe",
                "chat_id": "group",
                "chat_type": "group",
                "message_type": "post",
                "mentions": [{"id": {"open_id": "open-app-b"}}],
            },
        },
    }
    session.add(
        InboundEvent(
            bot_id=route.target_bot_id,
            platform="feishu",
            platform_msg_id=item.payload["_feishu_message_id"],
            kind="message",
            chat_type="group",
            chat_id="group",
            sender_platform_user_id="",
            payload={"mentions_bot": True, "raw": raw},
            reply_context={},
        )
    )
    await session.commit()


# ---- 跑到一半，发起这一轮的权限没了 -----------------------------------------------------


async def refused_everywhere(session, task, actor, target: str, reason: str) -> None:
    """名单查不到、求助也登记不了。"""
    attempts = (
        ("search_collaborators", {}),
        ("get_collaborator", {"id": target}),
        ("request_collaboration", {"collaborator_id": target, "question": "核实当前库存"}),
    )
    for name, arguments in attempts:
        with pytest.raises(ValueError, match=reason):
            await invoke(
                session,
                task_id=task.id,
                actor=str(actor.id),
                name=name,
                arguments=arguments,
                cipher=CIPHER,
            )
    for model in (BotCollaboration, HumanCollaboration):
        assert await session.scalar(select(model.id).where(model.source_task_id == task.id)) is None


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("employee_disabled", "source permission revoked"),
        ("asker_removed", "source permission revoked"),
        ("not_a_person", "human chat task required"),
        ("other_platform", "human chat task required"),
    ],
)
async def test_a_running_turn_loses_its_partners_with_its_permission(
    db_session, monkeypatch, change, reason
):
    a, b, actor, task, _ = await ready_pair(db_session, monkeypatch)
    colleague = User(login_name="expert", display_name="库存专家")
    db_session.add(colleague)
    await db_session.flush()
    db_session.add_all(
        [
            UserIdentity(user_id=colleague.id, platform="feishu", platform_user_id="expert-id"),
            BotHumanPartner(source_bot_id=a.id, user_id=colleague.id, responsibility="库存口径"),
            # 可用名单里有提问人：照常求助。
            BotAllowedUser(bot_id=a.id, user_id=a.created_by),
            BotAllowedUser(bot_id=a.id, user_id=actor.id),
        ]
    )
    await db_session.commit()
    found = await invoke(
        db_session,
        task_id=task.id,
        actor=str(actor.id),
        name="search_collaborators",
        arguments={},
        cipher=CIPHER,
    )
    await db_session.commit()
    assert [row["id"] for row in found["items"]] == [b.bot_key, human.partner_key(colleague.id)]

    event = await db_session.get(InboundEvent, task.inbound_event_id)
    if change == "employee_disabled":
        a.enabled = False
    elif change == "asker_removed":
        await db_session.delete(await db_session.get(BotAllowedUser, (a.id, actor.id)))
        # 别的员工的名单里有他，不算数。
        db_session.add(BotAllowedUser(bot_id=b.id, user_id=actor.id))
    elif change == "not_a_person":
        event.payload = {**event.payload, "sender": {"sender_type": "bot"}}
    else:
        event.platform = "wecom"
    await db_session.commit()
    for target in (b.bot_key, human.partner_key(colleague.id)):
        await refused_everywhere(db_session, task, actor, target, reason)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("employee_disabled", "source permission revoked"),
        ("owner_disabled", "source permission revoked"),
        ("someone_else", "capability actor mismatch"),
    ],
)
async def test_a_scheduled_run_loses_its_colleagues_with_its_owners_permission(
    db_session, change, reason
):
    bot, owner, colleague, _, _ = await setup_colleague(db_session)
    task = await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="cron_run", user_id=owner.id, payload={})
    )
    task.status = "running"
    await db_session.commit()
    target = human.partner_key(colleague.id)
    found = await invoke(
        db_session, task_id=task.id, actor=str(owner.id), name="search_collaborators", arguments={}
    )
    await db_session.commit()
    assert [row["id"] for row in found["items"]] == [target]
    if change == "employee_disabled":
        (await db_session.get(Bot, bot.id)).enabled = False
    elif change == "owner_disabled":
        (await db_session.get(User, owner.id)).status = "disabled"
    else:
        (await db_session.get(Task, task.id)).user_id = colleague.id
    await db_session.commit()
    await refused_everywhere(db_session, task, owner, target, reason)
